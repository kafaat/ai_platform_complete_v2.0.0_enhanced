"""Server-owned irrigation runtime orchestration.

Composes canonical water truth, the latest persisted irrigation capability graph,
commissioning executability and hourly energy windows into one recommendation-only
MPC schedule.  No agronomic or engineering truth is accepted from the client.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import asyncpg
from fastapi import HTTPException

from api.calibration_ingest import active_raw_activation
from api.canonical_irrigation_capability_graph import (
    irrigation_capability_graph_blocker,
    shared_battery_graph_candidate,
    shared_battery_mpc_constraints,
)
from api.canonical_water_state import _rowdict, resolve_canonical_water_state
from api.canonical_well_capability import (
    AQUIFER_ALLOCATION_UNVERIFIED,
    WATER_QUALITY_EC_REQUIRED,
    WATER_QUALITY_NOT_DECISION_GRADE,
    WATER_QUALITY_REQUIRED,
    WATER_QUALITY_STALE,
    WATER_QUALITY_TIMESTAMP_INVALID,
    evaluate_water_salinity_gate,
    water_quality_lock_key,
)
from api.connection_lease import TenantConnectionLease, released
from api.field_context import _field_weather_context
from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc
from api.irrigation_authoritative_reservation import read_shared_battery_reservation
from api.irrigation_automatic_reservation import (
    automatic_reservation_blocker,
    automatic_reservation_enabled,
)
from api.irrigation_commissioning_certification import shared_battery_recommendation_gate
from api.irrigation_source_binding import (
    AquiferPlanBudget,
    approved_aquifer_plan_budget,
    aquifer_allocation_blocker,
    resolve_active_bindings,
    source_assignment_transition_blocker,
    summarize_blend_water_quality,
)
from api.irrigation_state_guard import (
    changed_run_evidence,
    field_application_efficiency,
    ledger_trigger_basis,
    net_volume_limitations,
    sealed_run_source,
)
from api.lab_store import soil_opening_blocker
from api.persisted_canonical_repositories import (
    decode_jsonb,
    revalidate_persisted_irrigation_graph,
)
from api.platform_runtime import UserSchema, tenant_connection
from api.water_decision_bridge import ledger_opening_blocker
from api.water_ledger_auto import expert_fraction_version
from api.water_ledger_compute import last_entry_day
from api.weather_service_client import get_hourly_etc_product
from shared import automatic_irrigation_run as automatic_run
from shared.actuation_killswitch import is_safe_direction
from shared.agronomy.scheduled_depth import application_block
from shared.ai.advice_audit_receipt import KeepsUndeclaredKeys
from shared.knowledge.context_resolver import ContextResolver
from shared.knowledge.irrigation_context import IRRIGATION_RECOMMENDATION_CONTEXT
from shared.knowledge.providers import irrigation_capability_provider


def _digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


class _MalformedCanonicalRow(Exception):
    """عمودُ ``jsonb`` مخزَّنٌ لم يُفكّ إلى الشكل الذي يشترطه مستهلكُه.

    يُرفَع ليصير حجباً **مسمّى** بدل ``ValueError`` عارٍ يخرج 500: البنيةُ الفاسدة
    خبرٌ عن الصفّ لا عن الخدمة.
    """

    def __init__(self, column: str) -> None:
        super().__init__(column)
        self.column = column


def _decode_or_block(value: Any, default: Any, *, column: str) -> Any:
    """يفكّ، ويحوّل **نصّاً غيرَ صالح** إلى الحجب المسمّى نفسِه.

    ``decode_jsonb`` يستدعي ``json.loads``، فعمودٌ محفوظٌ مبتوراً (``"{"``) يرفع
    ``JSONDecodeError``. وهي ``ValueError`` تهرب من المنسّق خمسمئةً عاريةً لو لم
    تُلتقَط هنا — والصفُّ المبتور خبرٌ عن الصفّ كالبنية الفاسدة سواءً بسواء.
    """
    try:
        return decode_jsonb(value, default)
    except ValueError as exc:  # JSONDecodeError من json.loads
        raise _MalformedCanonicalRow(column) from exc


def _jsonb_object(value: Any, *, column: str) -> dict[str, Any]:
    """يفكّ عمودَ ``jsonb`` ويشترط أنّه كائن.

    ``asyncpg`` يُسلّم ``jsonb`` **نصّاً** ما لم يُسجَّل مُرمِّز، ومسبحُ التطبيق لا
    يُسجّله (يقيسه ``test_asyncpg_really_returns_jsonb_as_str_without_a_codec``).
    فـ``dict(<نصّ>)`` يرفع ``ValueError`` — وهو العطلُ نفسُه الذي وثّقه
    ``decode_jsonb`` حين أُصلح في العامل، وبقي هنا.
    """
    decoded = _decode_or_block(value, {}, column=column)
    if not isinstance(decoded, dict):
        raise _MalformedCanonicalRow(column)
    return dict(decoded)


def _jsonb_reasons(value: Any, *, column: str) -> list[str]:
    """يفكّ عمودَ ``jsonb`` ويشترط أنّه قائمةُ **نصوص**.

    ``list("[]")`` يُعيد ``['[', ']']`` **بلا خطأ** — فيصير سببا حجبٍ مختلقان من
    قوسين. الصمتُ هنا أخطرُ من الرفع، فتُشترَط البنية صراحةً.

    واشتراطُ نوع كلّ عنصر لا يزيد على اشتراط القائمة: ``[1]`` يمرّ قائمةً ثمّ يصير
    سببَ حجبٍ رقميّاً في حمولةٍ يقرؤها إنسان.
    """
    decoded = _decode_or_block(value, [], column=column)
    if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
        raise _MalformedCanonicalRow(column)
    return list(decoded)


def _blocked(
    *,
    field_id: str,
    reason: str,
    missing: list[str] | None = None,
    water_salinity: dict[str, Any] | None = None,
    requires_expert_review: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "blocked",
        "mode": "operational",
        "field_id": field_id,
        "reason": reason,
        "execution_allowed": False,
        "recommendation_only": True,
    }
    if missing:
        payload["missing"] = missing
    if water_salinity is not None:
        payload["water_salinity"] = water_salinity
    if requires_expert_review:
        payload["requires_expert_review"] = True
    payload["orchestration_digest"] = _digest(payload)
    return payload


async def _latest_capability_graph(conn, *, field_id: str, season_id: str) -> dict[str, Any] | None:
    row = await conn.fetchrow(
        """
        SELECT payload, well_id, capability_digest, status, operational_eligible
          FROM canonical_irrigation_capability_graphs
         WHERE field_id=$1 AND season_id=$2
         ORDER BY created_at DESC, capability_id DESC
         LIMIT 1
        """,
        field_id,
        season_id,
    )
    if row is None:
        return None
    payload = _jsonb_object(row["payload"], column="canonical_irrigation_capability_graphs.payload")
    if row["well_id"] is not None:
        payload["well_id"] = str(row["well_id"])
    # Both JSON aliases must agree with the persisted owner identity. Otherwise
    # a stale payload can select an executability gate for a different graph.
    owner_digest = str(row["capability_digest"])
    for key in ("irrigation_capability_digest", "capability_digest"):
        if key in payload and payload[key] != owner_digest:
            raise _MalformedCanonicalRow("canonical_irrigation_capability_graphs.payload")
        payload[key] = owner_digest
    # Eligibility belongs to the owner row, not to an older JSON snapshot.
    for key, owner_value in (
        ("status", str(row["status"])),
        ("operational_eligible", bool(row["operational_eligible"])),
    ):
        if key in payload and (
            type(payload[key]) is not type(owner_value) or payload[key] != owner_value
        ):
            raise _MalformedCanonicalRow("canonical_irrigation_capability_graphs.payload")
        payload[key] = owner_value
    if "evidence" in payload and not isinstance(payload["evidence"], dict):
        raise _MalformedCanonicalRow("canonical_irrigation_capability_graphs.payload.evidence")
    return payload


async def _latest_executability_gate(
    conn, *, field_id: str, season_id: str, capability_digest: str
) -> dict[str, Any] | None:
    row = await conn.fetchrow(
        """
        SELECT snapshot, execution_allowed, valid_until, blocking_reasons,
               executability_digest, commissioning_certification_digest,
               CASE WHEN snapshot->'shared_battery_recommendation_eligible' = 'true'::jsonb
                    THEN EXISTS (
                      SELECT 1 FROM irrigation_commissioning_certifications c
                       WHERE c.tenant_id = latest.tenant_id AND c.project_id = latest.project_id
                         AND c.field_id = latest.field_id AND c.season_id = latest.season_id
                         AND c.machine_id = latest.machine_id
                         AND c.controller_id::text = latest.snapshot->>'controller_id'
                         AND c.energy_system_id::text = latest.snapshot->>'energy_system_id'
                         AND c.irrigation_capability_digest = latest.irrigation_capability_digest
                         AND c.certification_digest = latest.commissioning_certification_digest
                         AND c.status = 'certified' AND c.operational_eligible
                         AND c.certification_scope @> '["shared_battery_recommendation"]'::jsonb
                         AND c.certified_at <= statement_timestamp()
                         AND c.valid_until = latest.valid_until
                         AND c.valid_until > statement_timestamp()
                    ) ELSE false END AS current_shared_certificate
          FROM (
            SELECT tenant_id, project_id, field_id, season_id, machine_id,
                   irrigation_capability_digest, snapshot, execution_allowed, valid_until, blocking_reasons,
                   executability_digest, commissioning_certification_digest,
                   count(*) OVER (PARTITION BY created_at) AS same_time_count
              FROM irrigation_executability_gates
             WHERE field_id::text=$1 AND season_id::text=$2
               AND irrigation_capability_digest=$3
             ORDER BY created_at DESC
             LIMIT 1
          ) latest
         WHERE same_time_count = 1
        """,
        field_id,
        season_id,
        capability_digest,
    )
    if row is None:
        return None
    payload = _jsonb_object(row["snapshot"], column="irrigation_executability_gates.snapshot")
    # A revoked certificate can leave the immutable gate snapshot unchanged.
    # Never fall back to an older gate when the latest one no longer qualifies.
    if (
        payload.get("shared_battery_recommendation_eligible") is True
        and row.get("current_shared_certificate") is not True
    ):
        return None
    valid_until = row["valid_until"]
    expired = valid_until is not None and valid_until <= datetime.now(UTC)
    allowed = bool(row["execution_allowed"]) and not expired
    payload.update(
        {
            "status": "executable" if allowed else "blocked",
            "execution_allowed": allowed,
            "valid_until": None if valid_until is None else valid_until.isoformat(),
            "blocking_reasons": _jsonb_reasons(
                row["blocking_reasons"],
                column="irrigation_executability_gates.blocking_reasons",
            )
            + (["COMMISSIONING_CERTIFICATION_EXPIRED"] if expired else []),
            "executability_digest": str(row["executability_digest"]),
            "commissioning_certification_digest": str(row["commissioning_certification_digest"]),
        }
    )
    return payload


async def _read_shared_battery_mpc_constraints(
    conn, *, graph: dict[str, Any], tenant_id: str, field_id: str, season_id: str
) -> dict[str, Any] | None:
    # Only an owner-read held receipt can provide positive energy to this solver.
    if not shared_battery_graph_candidate(graph):
        return None
    if any(
        graph.get(k) != v
        for k, v in (
            ("tenant_id", tenant_id),
            ("field_id", field_id),
            ("season_id", season_id),
        )
    ):
        return None
    evidence = graph["evidence"]
    battery = evidence["battery_energy_evidence"]
    observation = battery.get("battery_observation") or {}
    try:
        reservation = await read_shared_battery_reservation(
            conn,
            tenant_id=tenant_id,
            project_id=graph["project_id"],
            field_id=field_id,
            season_id=season_id,
            energy_system_id=graph["energy_system_id"],
            battery_id=observation["battery_id"],
            energy_capability_digest=evidence["energy_capability_digest"],
            battery_observation_digest=battery["battery_observation_digest"],
        )
    except (
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
        OSError,
        TimeoutError,
        ValueError,
        KeyError,
    ):
        return None
    return shared_battery_mpc_constraints(graph, reservation)


async def _hourly_forecast(
    *,
    tenant_id: str,
    field_id: str,
    water_state: dict[str, Any],
    capability: dict[str, Any],
    horizon_hours: int,
    conn,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Join Weather Engine native hourly ETc with governed energy windows.

    There is deliberately no daily temporal-disaggregation fallback. Missing or
    incomplete Weather Engine hours block M3 rather than silently changing semantics.
    """
    daily = list(water_state.get("forecast") or [])
    windows = list(capability.get("hourly_operating_windows") or [])
    if not daily or not windows:
        return [], {"status": "blocked", "reason": "hourly_inputs_missing"}

    evidence_location = (water_state.get("evidence") or {}).get("location") or {}
    lat = evidence_location.get("lat")
    lon = evidence_location.get("lon")
    if lat is None or lon is None:
        lat, lon, _, _, _ = await _field_weather_context(conn, field_id)

    kc_by_date = {
        str(item.get("date")): float(item["kc"])
        for item in daily
        if item.get("date") and item.get("kc") is not None
    }
    runoff_by_date = {
        str(item.get("date")): float(item.get("runoff_mm") or 0.0)
        for item in daily
        if item.get("date")
    }
    async with released(
        conn
    ):  # PERF-09: the hourly ETc product is fetched without a held connection
        product = await get_hourly_etc_product(
            lat=float(lat),
            lon=float(lon),
            horizon_hours=horizon_hours,
            daily_kc_by_date=kc_by_date,
            daily_runoff_mm_by_date=runoff_by_date,
            tenant_id=tenant_id,
        )
    if product.get("status") != "verified" or product.get("quality_status") != "provider_native":
        return [], product

    def exact_hour(value: Any) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            parsed = parsed.astimezone(UTC)
        except (ValueError, OverflowError):
            return None
        if parsed.minute or parsed.second or parsed.microsecond:
            return None
        return parsed

    def invalid_hour(reason: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [], {
            "status": "blocked",
            "reason": reason,
            "content_digest": product.get("content_digest"),
        }

    # Bind the two owner products by exact instants, never by rounding an hour or
    # silently replacing one weather observation with another at the same instant.
    weather_by_hour: dict[str, dict[str, Any]] = {}
    for item in product.get("hours") or []:
        hour = exact_hour(item.get("hour")) if isinstance(item, dict) else None
        if hour is None:
            return invalid_hour("native_hourly_etc_hour_invalid")
        key = hour.isoformat().replace("+00:00", "Z")
        if key in weather_by_hour:
            return invalid_hour("native_hourly_etc_hour_duplicate")
        weather_by_hour[key] = item
    output: list[dict[str, Any]] = []
    previous_hour: datetime | None = None
    for window in windows:
        hour = exact_hour(window.get("hour")) if isinstance(window, dict) else None
        if hour is None:
            return invalid_hour("energy_window_hour_invalid")
        canonical_hour = hour.isoformat().replace("+00:00", "Z")
        weather = weather_by_hour.get(canonical_hour)
        if weather is None:
            return [], {
                "status": "blocked",
                "reason": "native_hourly_etc_missing_for_energy_window",
                "missing_hour": canonical_hour,
                "content_digest": product.get("content_digest"),
            }
        # Each joined row represents one full hour of crop demand and pump capacity.
        # Counting rows alone would silently omit or double-count an interval.
        if previous_hour is not None and hour != previous_hour + timedelta(hours=1):
            expected_hour = previous_hour + timedelta(hours=1)
            return [], {
                "status": "blocked",
                "reason": "hourly_weather_energy_horizon_not_contiguous",
                "expected_hour": expected_hour.isoformat().replace("+00:00", "Z"),
                "received_hour": canonical_hour,
                "content_digest": product.get("content_digest"),
            }
        previous_hour = hour
        # A denied hour still contributes weather demand but cannot supply pump power.
        # Never infer permission from the loads that the pump requires.
        operational = window.get("operational", True) is True
        permitted = window.get("permitted_load_ids")
        if not isinstance(permitted, list) or not all(
            isinstance(load_id, str) and load_id.strip() for load_id in permitted
        ):
            if "permitted_load_ids" in window:
                operational = False
            permitted = []
        output.append(
            {
                "hour": canonical_hour,
                "et0_mm": float(weather["et0_mm"]),
                "kc": float(weather["kc"]),
                "etc_mm": float(weather["etc_mm"]),
                "effective_rain_mm": float(weather["effective_rain_mm"]),
                "net_crop_demand_mm": float(weather["net_crop_demand_mm"]),
                "maximum_available_power_kw": (
                    float(window.get("maximum_available_power_kw") or 0.0) if operational else 0.0
                ),
                "maximum_starting_kva": (
                    float(window.get("maximum_starting_kva") or 0.0) if operational else 0.0
                ),
                "energy_cost_per_kwh": float(window.get("energy_cost_per_kwh") or 0.0),
                "renewable_fraction": float(window.get("renewable_fraction") or 0.0),
                "permitted_load_ids": permitted,
                "energy_window_digest": str(window.get("energy_window_digest") or _digest(window)),
                "weather_hour_digest": str(weather["content_digest"]),
            }
        )
        if len(output) >= horizon_hours:
            break
    if len(output) < horizon_hours:
        return [], {
            "status": "blocked",
            "reason": "energy_window_horizon_incomplete",
            "expected_hours": horizon_hours,
            "received_hours": len(output),
        }
    return output, product


def _timestamptz(value: Any) -> datetime | None:
    """The solver emits ISO-8601 text (``…Z``); asyncpg binds ``TIMESTAMPTZ`` only from a
    ``datetime`` and raises ``DataError`` on text, so the hour is parsed here."""
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


async def _persist_schedule(conn, schedule: dict[str, Any]) -> None:
    """Idempotently persist a recommendation-only schedule and its actions.

    The volumes are the solver's own (net ``depth_mm × area_ha × 10`` m³ over the field's
    application efficiency, from the stored ``fields`` row), read strictly: v179 declares both volume columns
    ``NOT NULL`` with no default, so they were never optional, and a missing one must
    fail here rather than be stored as an invented zero.
    """
    row = await conn.fetchrow(
        """
        INSERT INTO hourly_irrigation_mpc_schedules (
            tenant_id, field_id, season_id, solver_version, status,
            recommendation_only, execution_allowed, horizon_start, horizon_hours,
            initial_depletion_mm, final_depletion_mm, required_refill_mm,
            scheduled_irrigation_mm, scheduled_volume_m3, water_state_digest,
            irrigation_capability_digest, commissioning_executability_digest,
            schedule_digest, payload
        ) VALUES (
            current_setting('app.current_tenant')::uuid, $1, $2, $3, $4,
            TRUE, FALSE, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16::jsonb
        )
        ON CONFLICT (tenant_id, schedule_digest) DO UPDATE SET
            payload = hourly_irrigation_mpc_schedules.payload
        RETURNING schedule_id
        """,
        schedule["field_id"],
        schedule["season_id"],
        schedule["solver_version"],
        schedule["status"],
        _timestamptz(schedule.get("horizon_start")),
        int(schedule.get("horizon_hours") or 0),
        float(schedule.get("initial_depletion_mm") or 0.0),
        float(schedule.get("final_depletion_mm") or 0.0),
        float(schedule.get("required_refill_mm") or 0.0),
        float(schedule.get("scheduled_irrigation_mm") or 0.0),
        float(schedule["scheduled_volume_m3"]),
        schedule["source_digests"]["water_state_digest"],
        schedule["source_digests"]["irrigation_capability_digest"],
        schedule["source_digests"]["commissioning_executability_digest"],
        schedule["schedule_digest"],
        json.dumps(schedule, default=str),
    )
    schedule_id = row["schedule_id"]
    for action in schedule.get("actions") or []:
        await conn.execute(
            """
            INSERT INTO hourly_irrigation_mpc_actions (
                tenant_id, schedule_id, action_hour, irrigation_depth_mm,
                irrigation_volume_m3, runtime_minutes, expected_energy_kwh, energy_cost,
                renewable_fraction, source_window_digest
            ) VALUES (
                current_setting('app.current_tenant')::uuid, $1, $2, $3, $4, $5, $6, $7, $8, $9
            ) ON CONFLICT (tenant_id, schedule_id, action_hour) DO NOTHING
            """,
            schedule_id,
            _timestamptz(action["hour"]),
            float(action["irrigation_depth_mm"]),
            float(action["irrigation_volume_m3"]),
            float(action["runtime_minutes"]),
            float(action["expected_energy_kwh"]),
            float(action["energy_cost"]),
            float(action["renewable_fraction"]),
            action["source_window_digest"],
        )


async def _aquifer_gate(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    start: datetime,
    end: datetime,
    budget_end: datetime | None = None,
) -> tuple[str | None, AquiferPlanBudget | None]:
    """The shared-aquifer gate over ``[start, end)``: ``(blocking reason, approved budget)``.

    A well field is no longer blocked outright: it passes when an approved budget covers the
    whole window, and that budget then caps the schedule. Without one — no budget, a declared
    synthetic one, a gap, an ambiguous field — ``AQUIFER_ALLOCATION_UNVERIFIED`` stays.
    ``budget_end`` narrows only the budget read to ``[start, budget_end)``; the well is still
    detected over the whole window.
    """
    blocker = await aquifer_allocation_blocker(
        conn, field_id, tenant_id=tenant_id, start=start, end=end
    )
    if blocker != AQUIFER_ALLOCATION_UNVERIFIED:
        return blocker, None
    budget = await approved_aquifer_plan_budget(
        conn, tenant_id=tenant_id, field_id=field_id, start=start, end=budget_end or end
    )
    if budget is None:
        return AQUIFER_ALLOCATION_UNVERIFIED, None
    return None, budget


async def _active_season_id(conn, field_id: str) -> str | None:
    return await conn.fetchval(
        "SELECT season_id FROM seasons WHERE field_id=$1 AND status='active' "
        "ORDER BY created_at DESC LIMIT 1",
        field_id,
    )


async def _domain_changed_since_snapshot(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    water: dict[str, Any],
    area: float,
    capability_digest: str,
    executability_digest: Any,
    execution_allowed: bool,
    recommendation_only_shared_battery: bool = False,
) -> list[str]:
    """Names of the domain facts that changed while the connection was released (PERF-09).

    The facts were read in earlier transactions; the weather calls ran without one. Before the
    schedule is returned or stored, the same rows are read again in the final transaction. A
    difference is reported, never silently recomputed. The aquifer budget is not listed here:
    its gate already runs after the last external call.
    """
    changed: list[str] = []
    evidence = water.get("evidence") or {}
    active_season = await _active_season_id(conn, field_id)
    if active_season is None or str(active_season) != season_id:
        changed.append("season")
    ledger = await conn.fetchrow(
        "SELECT ledger_date, depletion_mm, confidence, et0_mm, kc, etc_mm, rain_mm, decision, "
        "taw_mm, raw_mm FROM water_ledger WHERE field_id=$1 AND ledger_date<=$2 "
        "AND (ledger_date<$2 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL) ORDER BY ledger_date DESC LIMIT 1",
        field_id,
        last_entry_day(),
    )
    current = _rowdict(ledger) or {}
    threshold = {key: current.pop(key, None) for key in ("decision", "taw_mm", "raw_mm")}
    # The threshold may be another activation's by now, or the table's again. A row without one
    # follows the activation in force, so that is asked again.
    version = expert_fraction_version(threshold["decision"])
    if current and ledger_trigger_basis(threshold) is None:
        activation = await active_raw_activation(
            conn, tenant_id=tenant_id, field_id=field_id, season_id=season_id
        )
        version = activation["version"] if activation else None
    if (current or None) != evidence.get("ledger") or version != evidence.get(
        "raw_calibration_version"
    ):
        changed.append("water_ledger")
    row = await conn.fetchrow(
        "SELECT elevation_m, area_ha, lat, lon FROM fields WHERE field_id=$1", field_id
    )
    recorded_location = evidence.get("location") or {}
    recorded_elevation = recorded_location.get("elevation_m")
    # The weather product was fetched for these owner coordinates, not only its elevation.
    if row is not None and any(
        (None if row.get(key) is None else float(row[key])) != recorded_location.get(key)
        for key in ("lat", "lon")
    ):
        changed.append("field_location")
    if row is None or row["elevation_m"] is None or float(row["elevation_m"]) != recorded_elevation:
        changed.append("field_elevation")
    if row is None or row["area_ha"] is None or float(row["area_ha"]) != area:
        changed.append("field_area")
    try:
        capability = await _latest_capability_graph(conn, field_id=field_id, season_id=season_id)
        current_capability = (
            ""
            if capability is None
            else str(
                capability.get("irrigation_capability_digest")
                or capability.get("capability_digest")
                or ""
            )
        )
        if (
            capability is None
            or current_capability != capability_digest
            or (
                not shared_battery_graph_candidate(capability)
                if recommendation_only_shared_battery
                else irrigation_capability_graph_blocker(capability) is not None
            )
        ):
            changed.append("irrigation_capability")
        gate = await _latest_executability_gate(
            conn,
            field_id=field_id,
            season_id=season_id,
            capability_digest=capability_digest,
        )
        if (
            gate is None
            or gate.get("executability_digest") != executability_digest
            or gate.get("execution_allowed") is not execution_allowed
        ):
            changed.append("executability_gate")
    except _MalformedCanonicalRow:
        changed.append("canonical_runtime_row")
    return changed


async def _current_salinity_proof(
    conn,
    *,
    field_id: str,
    now: datetime,
    raise_on_read_error: bool = False,
    include_lab_ph: bool = False,
    round_for_display: bool = True,
) -> dict[str, Any] | None:
    """Apply the existing H5 gate to the current tenant-scoped owner bindings.

    A read failure is not an unbound field. The selected sample identity and verdict
    are stable evidence (no elapsed-age float) for both the solver digest and recheck.
    """
    import asyncpg

    try:
        options = {"include_lab_ph": True} if include_lab_ph else {}
        bindings = await resolve_active_bindings(conn, field_id, now=now, **options)
        if not bindings:
            return {"mode": "unbound_no_active_source_assignment", "enforced": False}
        verdicts = []
        for binding in bindings:
            quality = binding["water_quality"]
            gate = evaluate_water_salinity_gate(
                maximum_allowed_ec_ds_m=binding["maximum_allowed_ec_ds_m"],
                water_quality=quality,
                now=now,
                require_decision_grade=True,
                non_decision_grade_sample_present=binding["non_decision_grade_sample_present"],
                pending_hazard_present=binding.get("pending_hazard_present", False),
                unvalidated_hazard_present=binding.get("unvalidated_hazard_present", False),
                late_hazard_present=binding.get("late_hazard_present", False),
            )
            # Observation coverage is opt-in. Preserve the solver and pre-open proofs.
            lab = (
                {"certified_lab_ph": (quality or {}).get("certified_lab_ph")}
                if include_lab_ph
                else {}
            )
            verdicts.append(
                {
                    **lab,
                    "water_source_id": binding["water_source_id"],
                    "water_quality_sample_id": binding.get("water_quality_sample_id"),
                    "sampled_at": (quality or {}).get("sampled_at"),
                    "priority": binding["priority"],
                    "mixing_ratio": binding["mixing_ratio"],
                    "status": gate["status"],
                    "blocking_reasons": gate["blocking_reasons"],
                    "water_ec_ds_m": gate["water_ec_ds_m"],
                    "maximum_allowed_ec_ds_m": gate["maximum_allowed_ec_ds_m"],
                    "water_quality_tier": gate["water_quality_tier"],
                }
            )
        return {
            "mode": "server_bound_sources",
            "enforced": True,
            "source_verdicts": verdicts,
            "blend_water_quality": summarize_blend_water_quality(
                bindings, round_for_display=round_for_display
            ),
        }
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        if raise_on_read_error:
            raise
        return None
    except (ValueError, OverflowError):
        return None


def _salinity_blocker(proof: dict[str, Any] | None) -> str | None:
    if proof is None:
        return "water_source_binding_unresolved"
    if any(item["status"] == "blocked" for item in proof.get("source_verdicts", [])):
        return "water_salinity_gate_blocked"
    return None


# Leave time for the signed HTTP round trip inside the actuator's two-second budget.
_AUTOMATIC_PREOPEN_TIMEOUT_SECONDS = 1.5


async def automatic_irrigation_preopen(
    *,
    actor: UserSchema,
    field_id: str,
    device_id: str,
    duration_ms: int,
    execution_request_id: str | None,
    dispatch_authorization_id: str | None = None,
    execution_plan_id: str | None = None,
    run_opening: int | None = None,
) -> dict[str, Any]:
    """One read-only owner verdict for a signed, automatic valve-opening request.

    An opening of a sealed run (ADR-0060) also needs what the run was approved on to be what the
    records say now: its flow proof, soak, valve, actuator, area and efficiency.
    """

    tenant = str(actor.tenant_id)
    try:
        async with asyncio.timeout(_AUTOMATIC_PREOPEN_TIMEOUT_SECONDS):
            # Asked before a connection is taken: none is held while another service answers.
            sealed = await sealed_run_source(
                tenant_id=tenant,
                field_id=field_id,
                dispatch_authorization_id=dispatch_authorization_id,
                execution_plan_id=execution_plan_id,
                run_opening=run_opening,
            )
            # The quality gate must see a writer's commit after it waits for the source lock.
            async with tenant_connection(actor, read_only=True) as conn:
                bound = await conn.fetchval(
                    """SELECT EXISTS (
                           SELECT 1 FROM iot_devices
                           WHERE tenant_id=$1::uuid AND device_id=$2 AND field_id=$3
                             AND type='actuator'
                       )""",
                    tenant,
                    device_id,
                    field_id,
                )
                if bound is not True:
                    raise HTTPException(404, "actuator_field_binding_unavailable")
                if isinstance(sealed, dict) and await changed_run_evidence(
                    lambda: nullcontext(conn),
                    sealed,
                    tenant_id=tenant,
                    field_id=field_id,
                    own_plan_id=execution_plan_id,
                ):
                    sealed = automatic_run.EVIDENCE_CHANGED
                reason = (
                    sealed
                    if isinstance(sealed, str)
                    else await water_quality_action_blocker(
                        conn,
                        tenant_id=tenant,
                        field_id=field_id,
                        opening_duration_ms=duration_ms,
                        opening_device_id=device_id,
                        dispatch_authorization_id=dispatch_authorization_id,
                    )
                    or await soil_opening_blocker(conn, tenant_id=tenant, field_id=field_id)
                )
            if reason is None:  # asked with no connection held, as above
                reason = await ledger_opening_blocker(
                    actor=actor,
                    field_id=field_id,
                    device_id=device_id,
                    dispatch_authorization_id=dispatch_authorization_id,
                    execution_plan_id=execution_plan_id,
                )
    except (
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
        OSError,
        TimeoutError,
    ) as exc:
        raise HTTPException(503, "water_preopen_unavailable") from exc
    named = {
        "dispatch_authorization_id": dispatch_authorization_id,
        "execution_plan_id": execution_plan_id,
        "run_opening": run_opening,
    }
    return {
        "tenant_id": tenant,
        "field_id": field_id,
        "device_id": device_id,
        "duration_ms": duration_ms,
        "execution_request_id": execution_request_id,
        # Echoed only when named, so that an actuator compares exactly what it asked.
        **{name: value for name, value in named.items() if value is not None},
        "allowed": reason is None,
        "reason": reason,
    }


# A block for these alone says there is no usable measurement: take a sample. Any other reason
# is about the water itself: stop using the source.
_SAMPLE_EVIDENCE_REASONS = frozenset(
    {
        WATER_QUALITY_EC_REQUIRED,
        WATER_QUALITY_NOT_DECISION_GRADE,
        WATER_QUALITY_REQUIRED,
        WATER_QUALITY_STALE,
        WATER_QUALITY_TIMESTAMP_INVALID,
    }
)


async def water_quality_action_blocker(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    wait_for_writers: bool = True,
    opening_duration_ms: int | None = None,
    opening_device_id: str | None = None,
    dispatch_authorization_id: str | None = None,
) -> str | None:
    """The planning salinity gate, read again at the moment water is about to be drawn.

    A plan is approved on the evidence of its time; a hazard recorded since must stop it
    (DECISION-02, ADR-0045). Call it inside the action's transaction as its last check: it takes
    the sample writer's per-source locks (in key order), so a decision about the source (an
    in-limit result, an approval, a rejection that puts a hazard back in force) is waited for,
    and then reads in a fresh statement. A result above the limit takes no lock (ADR-0045, item
    18), so it counts from its commit: one still uncommitted at this read comes after the action. Returns the blocking reason; a failed read blocks. Never call it to
    stop, complete or settle: those must not wait for water evidence. A reservation only plans
    the water (``wait_for_writers=False``, no lock); the start reads again.
    ``water_quality_sample_required`` names a block for missing or unusable evidence alone.
    Automatic starts require a source, sample and EC limit. Check the opening window after
    waiting for writers. For a well, verify the existing hold under the signed dispatch
    authorization. Read errors propagate so a transient owner failure can be retried.
    """
    automatic = opening_duration_ms is not None
    try:
        sources = await conn.fetch(
            "SELECT DISTINCT water_source_id FROM field_irrigation_source_assignments "
            "WHERE tenant_id = $1::uuid AND field_id = $2 AND status = 'active'",
            str(tenant_id),
            field_id,
        )
        locked_sources = {str(s["water_source_id"]) for s in sources}
        keys = {water_quality_lock_key(str(tenant_id), source) for source in locked_sources}
        for key in sorted(keys) if wait_for_writers else ():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", key)
        # The later of both clocks: a hazard dated by either is never "in the future" here.
        now = max(datetime.now(UTC), await conn.fetchval("SELECT clock_timestamp()"))
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        if automatic:
            raise
        return "water_source_binding_unresolved"
    proof = await _current_salinity_proof(
        conn, field_id=field_id, now=now, raise_on_read_error=automatic
    )
    blocker = _salinity_blocker(proof)
    if blocker == "water_salinity_gate_blocked":
        reasons = {
            reason for source in proof["source_verdicts"] for reason in source["blocking_reasons"]
        }
        if reasons <= _SAMPLE_EVIDENCE_REASONS:
            blocker = "water_quality_sample_required"
    if opening_duration_ms is not None:
        verdicts = proof.get("source_verdicts", []) if proof else []
        source_ids = {source["water_source_id"] for source in verdicts}
        if not source_ids <= locked_sources:
            return "water_source_assignment_changes_in_horizon"
        end = now + timedelta(milliseconds=opening_duration_ms)
        well_reason = await aquifer_allocation_blocker(
            conn,
            field_id,
            tenant_id=tenant_id,
            start=now,
            end=end,
            raise_on_read_error=True,
        )
        check_source_transition = partial(
            source_assignment_transition_blocker,
            conn,
            field_id,
            tenant_id=tenant_id,
            start=now,
            end=end,
            expected_source_ids=source_ids if proof is not None else None,
            raise_on_read_error=True,
        )
        if reason := await check_source_transition():
            return reason
        is_well = well_reason == AQUIFER_ALLOCATION_UNVERIFIED
        if well_reason and not is_well:
            return well_reason
        if is_well and (
            not dispatch_authorization_id
            or not opening_device_id
            or not automatic_reservation_enabled()
        ):
            return "automatic_well_reservation_required"
        if blocker:
            return blocker
        if not verdicts:
            return "water_source_binding_unresolved"
        if any(
            not source["water_quality_sample_id"] or source["maximum_allowed_ec_ds_m"] is None
            for source in verdicts
        ):
            return "water_quality_evidence_required"
        if is_well:
            reason = await automatic_reservation_blocker(
                conn,
                tenant_id=tenant_id,
                dispatch_authorization_id=dispatch_authorization_id,
                field_id=field_id,
                device_id=opening_device_id,
                duration_ms=opening_duration_ms,
                now=now,
            )
            # The reservation query can see a newer snapshot under READ COMMITTED.
            # A newly assigned source cannot borrow this opening's earlier salinity proof.
            return reason or await check_source_transition()
    return blocker


async def orchestrate_irrigation_recommendation(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    horizon_hours: int = 48,
    persist: bool = True,
    expected_season_id: str | None = None,
) -> dict[str, Any]:
    """Resolve and schedule a server-owned operational irrigation recommendation."""
    horizon_hours = max(1, min(int(horizon_hours), 72))
    now = datetime.now(UTC)
    # Approval belongs to the solver's own hour-aligned window, known only after the forecast
    # (checked below). Before it, a well field is refused early only when no approved budget
    # covers even the rest of the current hour, which every window planning this hour or a
    # later one contains; a wall-clock end (``now + horizon``) would demand coverage past the
    # last planned hour and refuse a quota ending on that hour boundary.
    blocker, horizon_budget = await _aquifer_gate(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        start=now,
        end=now + timedelta(hours=horizon_hours),
        budget_end=now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
    )
    if blocker:
        return _blocked(field_id=field_id, reason=blocker)
    active_season = await _active_season_id(conn, field_id)
    if active_season is None:
        return _blocked(field_id=field_id, reason="no_active_season")
    season_id = str(active_season)
    if expected_season_id is not None and expected_season_id != season_id:
        return _blocked(field_id=field_id, reason="season_mismatch")
    area = await conn.fetchval("SELECT area_ha FROM fields WHERE field_id=$1", field_id)
    if area is None or float(area) <= 0:
        return _blocked(field_id=field_id, reason="valid_field_area_required")

    # صفٌّ مخزَّنٌ بِبنيةٍ فاسدة يُحجَب بسببٍ يُسمّي العمود، ولا يخرج 500: الخللُ في
    # الصفّ لا في الخدمة، ومن يقرأ الحجب يعرف أيّ عمودٍ يُصلح.
    try:
        capability = await _latest_capability_graph(conn, field_id=field_id, season_id=season_id)
        if capability is None:
            return _blocked(
                field_id=field_id,
                reason="canonical_irrigation_capability_graph_missing",
            )
        shared_battery = shared_battery_graph_candidate(capability)
        if (
            graph_blocker := irrigation_capability_graph_blocker(capability)
        ) and not shared_battery:
            return _blocked(field_id=field_id, reason=graph_blocker)
        solver_capability = capability
        if shared_battery:
            if horizon_hours > 24:
                return _blocked(field_id=field_id, reason="shared_battery_horizon_exceeds_24_hours")
            solver_capability = await _read_shared_battery_mpc_constraints(
                conn,
                graph=capability,
                tenant_id=tenant_id,
                field_id=field_id,
                season_id=season_id,
            )
            if solver_capability is None:
                return _blocked(field_id=field_id, reason="shared_battery_reservation_required")
        capability_digest = str(
            capability.get("irrigation_capability_digest")
            or capability.get("capability_digest")
            or ""
        )
        gate = await _latest_executability_gate(
            conn,
            field_id=field_id,
            season_id=season_id,
            capability_digest=capability_digest,
        )
    except _MalformedCanonicalRow as exc:
        return _blocked(
            field_id=field_id,
            reason="canonical_runtime_row_malformed",
            missing=[exc.column],
        )
    if gate is None:
        return _blocked(field_id=field_id, reason="commissioning_executability_gate_missing")
    # Never relabel the persisted commissioning gate as executable. The
    # owner-read allocation and the explicit, non-executing attestation must agree.
    shared_proof = None
    if shared_battery:
        shared_proof = shared_battery_recommendation_gate(
            capability=solver_capability, commissioning_gate=gate
        )
        if shared_proof is None:
            return _blocked(field_id=field_id, reason="shared_battery_commissioning_gate_required")

    # A persisted well graph can outlive the binding, the evidence or the allocation.
    evidence = capability["evidence"]
    well_graph = bool(capability.get("well_id") or evidence.get("well_capability_digest"))
    if well_graph and horizon_budget is None:
        return _blocked(field_id=field_id, reason=AQUIFER_ALLOCATION_UNVERIFIED)
    if (well_graph or shared_battery) and not await revalidate_persisted_irrigation_graph(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        capability_digest=capability_digest,
        **({"recommendation_only_shared_battery": True} if shared_battery else {}),
    ):
        return _blocked(field_id=field_id, reason="canonical_irrigation_sources_changed")

    # The daily recommendation already enforces this owner policy. Hourly is also
    # operational planning, so a configured source limit cannot be skipped here.
    salinity_checked_at = datetime.now(UTC)
    salinity = await _current_salinity_proof(conn, field_id=field_id, now=salinity_checked_at)
    if reason := _salinity_blocker(salinity):
        return _blocked(
            field_id=field_id,
            reason=reason,
            water_salinity=salinity,
            requires_expert_review=True,
        )
    salinity_digest = _digest(salinity)

    # عقدُ المعرفة يُحَلّ **قبل** الجدولة: المعرفة التي تقوم عليها التوصية
    # مُعلَنةٌ في مكانٍ واحد ويُفشِل غيابُها هنا بسببٍ يسمّي المفتاح، بدل أن
    # يظهر لاحقاً بـ`COMPLETE_ENGINEERING_CAPABILITY_REQUIRED` الذي يجمع خمسة
    # حقول في سببٍ واحد فلا يقول أيّها الغائب.
    #
    # ولا يُوسّع هذا الحجب: المُجدوِل يشترط أصلاً عمقاً موجباً، فما يحجبه
    # المُحلِّل (غائبٌ أو ليس عدداً أو بلا بصمة مُنتِجه) مُحتوىً في ما يحجبه.
    context = ContextResolver(
        {"canonical_irrigation_capability_graph": irrigation_capability_provider(solver_capability)}
    ).resolve(IRRIGATION_RECOMMENDATION_CONTEXT)
    if not context.satisfied:
        return _blocked(
            field_id=field_id,
            reason="knowledge_context_unsatisfied",
            missing=list(context.blocking_reasons),
        )
    safe_depth_provenance = context.provenance("irrigation.maximum_safe_depth_mm_event")

    async def check_weather_scope() -> str | None:
        if str(await _active_season_id(conn, field_id)) != season_id:
            return "season"
        try:
            current = await _latest_capability_graph(conn, field_id=field_id, season_id=season_id)
        except _MalformedCanonicalRow as exc:
            return exc.column
        if current is None or (
            not shared_battery_graph_candidate(current)
            if shared_battery
            else irrigation_capability_graph_blocker(current) is not None
        ):
            return "irrigation_capability_graph"
        current_digest = current.get("irrigation_capability_digest") or current.get(
            "capability_digest"
        )
        if current_digest != capability_digest:
            return "irrigation_capability_graph"
        return None

    water = await resolve_canonical_water_state(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        horizon_days=max(1, (horizon_hours + 23) // 24),
        expected_season_id=season_id,
        check_weather_scope=check_weather_scope,
    )
    water_dict = water if isinstance(water, dict) else water.to_dict()
    if water_dict.get("status") == "blocked" or not water_dict.get("season_id"):
        return _blocked(
            field_id=field_id,
            reason=str(water_dict.get("reason") or "canonical_water_state_blocked"),
            missing=water_dict.get("missing"),
        )

    if str(water_dict["season_id"]) != season_id:
        return _blocked(field_id=field_id, reason="season_mismatch")

    changed = await check_weather_scope()
    if changed is not None:
        return _blocked(
            field_id=field_id,
            reason="domain_state_changed_during_evaluation",
            missing=[changed],
        )

    hourly, hourly_product = await _hourly_forecast(
        tenant_id=tenant_id,
        field_id=field_id,
        water_state=water_dict,
        capability=solver_capability,
        horizon_hours=horizon_hours,
        conn=conn,
    )
    if not hourly:
        return _blocked(
            field_id=field_id,
            reason=str(hourly_product.get("reason") or "native_hourly_etc_unavailable"),
            missing=hourly_product.get("missing"),
        )
    # Weather-normalized instants are the actual solver windows. Check their full intervals.
    hours = [datetime.fromisoformat(item["hour"].replace("Z", "+00:00")) for item in hourly]
    window_start = min(datetime.now(UTC), min(hours))
    window_end = max(hours) + timedelta(hours=1)
    # The current sample cannot qualify a different assignment later in the plan.
    # Include the proof instant even if upstream I/O advanced the clock.
    salinity_window_start = min(salinity_checked_at, min(hours))
    if reason := await source_assignment_transition_blocker(
        conn,
        field_id,
        tenant_id=tenant_id,
        start=salinity_window_start,
        end=window_end,
    ):
        return _blocked(field_id=field_id, reason=reason, requires_expert_review=True)
    blocker, aquifer_budget = await _aquifer_gate(
        conn, tenant_id=tenant_id, field_id=field_id, start=window_start, end=window_end
    )
    if blocker:
        return _blocked(field_id=field_id, reason=blocker)
    if well_graph and aquifer_budget is None:
        # The graph's well can outlive the binding: with no well assignment over these hours
        # there is no budget to read, and a budget for some other window is none for them.
        return _blocked(field_id=field_id, reason=AQUIFER_ALLOCATION_UNVERIFIED)
    water_allocation = (
        None
        if aquifer_budget is None
        else {
            "remaining_m3": aquifer_budget.remaining_m3,
            "digest": aquifer_budget.digest,
        }
    )
    # The solver's depths refill the root zone (net); its volumes are what the pump must give.
    efficiency = await field_application_efficiency(conn, field_id)
    net_only = net_volume_limitations(efficiency)
    if shared_battery and net_only:
        return _blocked(field_id=field_id, reason="shared_battery_application_efficiency_required")
    if (graph_blocker := irrigation_capability_graph_blocker(capability)) and not shared_battery:
        return _blocked(field_id=field_id, reason=graph_blocker)
    schedule = solve_hourly_energy_aware_mpc(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        canonical_water_state=water_dict,
        irrigation_capability=solver_capability,
        commissioning_gate=gate,
        hourly_forecast=hourly,
        area_ha=float(area),
        application_efficiency=None if net_only else efficiency,
        maximum_horizon_hours=horizon_hours,
        water_allocation=water_allocation,
        hourly_weather_product_digest=hourly_product["content_digest"],
        water_salinity_digest=salinity_digest,
    ).to_dict()
    schedule["application"] = application_block(
        schedule["scheduled_irrigation_mm"], efficiency, volumes_are_net=bool(net_only)
    )
    if net_only:
        schedule["limitations"] = [*schedule["limitations"], *net_only]
        schedule["status"] = "degraded" if schedule["status"] == "verified" else schedule["status"]
    schedule["water_salinity"] = salinity
    if shared_battery:
        schedule["shared_battery_allocation"] = solver_capability["shared_battery_allocation"]
        schedule["shared_battery_recommendation_gate"] = shared_proof
        schedule["execution_allowed"] = False
        schedule["recommendation_only"] = True
    if aquifer_budget is not None:
        # Recommendation only: the share is read and capped here, never reserved. The governed
        # reservation entry point (reserve_authoritative_intent) charges and re-verifies it for a
        # well field from the period's budget_digest: manual irrigation always, automatic
        # irrigation when it executes behind AUTOMATIC_IRRIGATION_RESERVATION_ENABLED (ADR-0058).
        schedule["aquifer_allocation"] = aquifer_budget.to_dict()
    schedule["hourly_weather_product_digest"] = hourly_product["content_digest"]
    schedule["hourly_weather_quality"] = hourly_product["quality_status"]
    schedule["hourly_weather_source"] = "weather-engine/open-meteo-fao-et0"
    schedule["mode"] = "recommendation_only" if shared_battery else "operational"
    schedule["facts_source"] = "server_owned_canonical_truth"
    # المعرفة التي بُنِيت عليها التوصية تُصدَر **بنَسَبها**، لا بقيمتها وحدها:
    # قارئُ الجدول يحتاج أن يعرف من أيّ مُنتِجٍ جاء الحدّ الآمن وبأيّ بصمة،
    # وإلّا صار الرقم حقيقةً بلا سبيلٍ إلى مصدرها.
    schedule["knowledge_context"] = {
        "task": IRRIGATION_RECOMMENDATION_CONTEXT.task,
        "irrigation.maximum_safe_depth_mm_event": context.require(
            "irrigation.maximum_safe_depth_mm_event"
        ),
        "source_of_truth": safe_depth_provenance.source_of_truth,
        "producer": safe_depth_provenance.producer,
        "observed_at": safe_depth_provenance.observed_at,
        "evidence_refs": list(safe_depth_provenance.evidence_refs),
    }
    schedule["orchestration_digest"] = _digest(
        {
            "schedule_digest": schedule["schedule_digest"],
            "field_id": field_id,
            "season_id": season_id,
            "capability_digest": capability_digest,
            "executability_digest": gate.get("executability_digest"),
            "hourly_weather_product_digest": hourly_product.get("content_digest"),
            **(
                {}
                if aquifer_budget is None
                else {"aquifer_allocation_digest": aquifer_budget.digest}
            ),
        }
    )
    if isinstance(conn, TenantConnectionLease) and conn.releases:
        changed = await _domain_changed_since_snapshot(
            conn,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            water=water_dict,
            area=float(area),
            capability_digest=capability_digest,
            executability_digest=gate.get("executability_digest"),
            execution_allowed=gate.get("execution_allowed") is True,
            **({"recommendation_only_shared_battery": True} if shared_battery else {}),
        )
        if changed:
            return _blocked(
                field_id=field_id,
                reason="domain_state_changed_during_evaluation",
                missing=changed,
            )
    # Revalidate again after upstream calls and before returning or persisting.
    # This is read-only; publication and approval remain explicit owner actions.
    if (graph_blocker := irrigation_capability_graph_blocker(capability)) and not shared_battery:
        return _blocked(field_id=field_id, reason=graph_blocker)
    if (well_graph or shared_battery) and not await revalidate_persisted_irrigation_graph(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        capability_digest=capability_digest,
        **({"recommendation_only_shared_battery": True} if shared_battery else {}),
    ):
        return _blocked(field_id=field_id, reason="canonical_irrigation_sources_changed")
    # The lease may have released its transaction while resolving upstream weather.
    # Re-read the same owner evidence before returning or persisting the schedule.
    current_salinity = await _current_salinity_proof(conn, field_id=field_id, now=datetime.now(UTC))
    if reason := _salinity_blocker(current_salinity):
        return _blocked(
            field_id=field_id,
            reason=reason,
            water_salinity=current_salinity,
            requires_expert_review=True,
        )
    if _digest(current_salinity) != salinity_digest:
        return _blocked(
            field_id=field_id,
            reason="water_salinity_evidence_changed",
            water_salinity=current_salinity,
            requires_expert_review=True,
        )
    if reason := await source_assignment_transition_blocker(
        conn,
        field_id,
        tenant_id=tenant_id,
        start=salinity_window_start,
        end=window_end,
    ):
        return _blocked(field_id=field_id, reason=reason, requires_expert_review=True)
    if shared_battery:
        # Weather I/O may have released the tenant transaction. Do not return or
        # persist a schedule based on a lease that expired/changed in the interim.
        fresh = await _read_shared_battery_mpc_constraints(
            conn,
            graph=capability,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
        )
        if (
            fresh is None
            or fresh["shared_battery_allocation"] != solver_capability["shared_battery_allocation"]
        ):
            return _blocked(field_id=field_id, reason="shared_battery_reservation_changed")
        # Re-read the commissioning gate too, even if the connection was never
        # released; expiry or a changed source must invalidate the recommendation.
        try:
            fresh_gate = await _latest_executability_gate(
                conn,
                field_id=field_id,
                season_id=season_id,
                capability_digest=capability_digest,
            )
        except _MalformedCanonicalRow:
            return _blocked(field_id=field_id, reason="shared_battery_commissioning_gate_changed")
        if (
            shared_battery_recommendation_gate(capability=fresh, commissioning_gate=fresh_gate)
            != shared_proof
        ):
            return _blocked(field_id=field_id, reason="shared_battery_commissioning_gate_changed")
        # No positive battery recommendation enters the existing operational
        # schedule ledger before its downstream consumers are independently qualified.
        schedule["persistence_status"] = "recommendation_only_not_persisted"
        return schedule
    if persist and schedule["status"] in {"verified", "degraded", "blocked"}:
        # The HTTP lease reopens after upstream I/O. Apply v287's write scope in
        # the final transaction, not merely the field's earlier read visibility.
        if isinstance(conn, TenantConnectionLease):
            allowed = await conn.fetchval(
                "SELECT current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on' "
                "OR EXISTS (SELECT 1 FROM fields f WHERE f.field_id = $1 "
                "AND (current_setting('app.current_role', true) = 'owner' "
                "OR f.farm_id IS NOT NULL))",
                field_id,
            )
            if allowed is not True:
                return _blocked(field_id=field_id, reason="field_write_scope_denied")
        if (
            graph_blocker := irrigation_capability_graph_blocker(capability)
        ) and not shared_battery:
            return _blocked(field_id=field_id, reason=graph_blocker)
        await _persist_schedule(conn, schedule)
        schedule["persistence_status"] = "persisted"
    else:
        schedule["persistence_status"] = "not_requested"
    return schedule


# ─── DECISION-02 (ADR-0045) at the execute endpoint: no opening is queued on blocked water ───
class ExecutionRequest(KeepsUndeclaredKeys):
    dispatch_authorization_id: str
    execution_plan_id: str
    decision_id: str
    target_type: str
    target_id: str
    operation_type: str
    command_payload: dict = {}
    idempotency_key: str


def water_opening_fields(req: ExecutionRequest) -> list[str]:
    """The fields an equipment command would open water on; empty for a task, a close or a stop.

    decision-service reads the same two layers and refuses an opening whose field is absent or
    not its decision's, so a field named wrongly here opens nothing.
    """
    inner = req.command_payload.get("payload")
    layers = [req.command_payload, inner if isinstance(inner, dict) else {}]
    commands = [layer[k] for layer in layers for k in ("command", "cmd") if layer.get(k)]
    if req.target_type == "task" or (commands and all(is_safe_direction(c) for c in commands)):
        return []
    return sorted({str(la["field_id"]).strip() for la in layers if la.get("field_id")})


async def refuse_opening_on_blocked_water(req: ExecutionRequest, user: UserSchema) -> None:
    """DECISION-02: an early 409 when the field's water source is blocked now.

    The authorization is not consumed. This is not the last check: the water can change while the
    request is queued, so automatic execution stays off until the actuator reads this again just
    before OPEN.
    """
    if not (fields := water_opening_fields(req)):
        return
    hazard = None
    try:
        async with tenant_connection(user) as conn:
            for field_id in fields:
                hazard = hazard or await water_quality_action_blocker(
                    conn, tenant_id=str(user.tenant_id), field_id=field_id
                )
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        hazard = "water_source_binding_unresolved"
    if hazard:
        raise HTTPException(status_code=409, detail=hazard)
