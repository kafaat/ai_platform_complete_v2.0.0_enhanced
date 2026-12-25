"""api/feasibility_models.py — نماذج الجدوى الاقتصاديّة (Feasibility)
==================================================================
شريحة من تفكيك ``api/main.py`` (نمط B1): نموذج طلب الجدوى الاقتصاديّة
مُستخرَج حرفيّاً ليُستورَد من ``api/routers/economics.py``.

النموذج مكتفٍ ذاتيّاً (pydantic + المكتبة القياسيّة + ثابت إصدار مخطّط الـMPC
الساعيّ فقط) — لا يعتمد على رموز ``api.main`` الخاصّة.

سلسلة قابلة للتتبّع: تصميم/محاكاة ← كمّيّات موثَّقة ← تكلفة/جدوى
---------------------------------------------------------------------
Design/simulation → documented quantities → cost/feasibility.

1. **Annual quantities derived from a governed simulation** (``QuantityDerivation``).
   A lifecycle ``SupplyOption`` may carry ``derived_from`` INSTEAD of the manual
   ``annual_delivered_m3`` / ``annual_energy_kwh``. Supplying a manual value together
   with ``derived_from`` is refused (two sources for one quantity). Manual input keeps
   working unchanged.

   Accepted source results (their real output structures, never re-shaped):

   * ``hourly_energy_aware_mpc`` — ``HourlyEnergyAwareMPCSchedule.to_dict()`` from
     ``api/hourly_energy_aware_irrigation_mpc.py``. Water = Σ ``actions[].irrigation_volume_m3``
     and energy = Σ ``actions[].expected_energy_kwh`` (the solver's own volume × the
     capability graph's ``specific_energy_kwh_m3``); both must agree with the schedule's
     ``scheduled_volume_m3`` / ``objectives.j2_total_energy_kwh``. Simulated hours =
     ``horizon_hours``. ``source_digest`` must equal the schedule's ``schedule_digest``.
     A blocked schedule carries no quantities and is refused.
     **Soil-storage correction.** The MPC is a refill controller, so the volume it
     schedules in one short window (≤ 72 h) depends on the depletion it started from.
     The annualisable quantity is therefore the window's *net demand*,
     ``scheduled_irrigation_mm + (final_depletion_mm − initial_depletion_mm)``, converted
     with the schedule's own m³/mm and kWh/m³ ratios (``_soil_storage_correction``); two
     windows with the same weather and capability give the same annual quantity whatever
     their starting depletion. A window that irrigates nothing while its depletion grows
     has no ratio and is refused (``window_soil_storage_change_not_annualisable``).
   * ``reservoir_booster_hourly_plan`` — ``ReservoirBoosterNetworkResult`` from
     ``api/irrigation_engineering_workspace.py`` whose ``reservoir_balance.hourly_scenario``
     is the ``simulate_hours`` output (``api/irrigation_network.py``). Water = Σ
     ``hours[].delivered_m3``, energy = Σ ``hours[].energy_used_kwh`` (booster only).
     Simulated hours = ``len(hours)``. ``source_digest`` must equal the result's
     ``content_digest``. A ``fail``/``incomplete`` result is refused.

   Annualisation method ``representative_period_scaling.v1`` (explicit, no hidden
   climate model): each period is a simulated window that represents
   ``represented_hours_per_year`` hours of a 365-day (8760 h) year::

       annual_q = Σ_periods  annualisable_q(period) × represented_hours / simulated_hours

   ``annualisable_q`` is the storage-corrected net demand for an MPC window and the
   delivered quantity itself for the demand-driven booster plan (its reservoir buffers
   the well, not the root zone). The row keeps both the scheduled (``simulated_*``) and
   the annualisable values, and the correction's inputs (initial/final depletion, ratios,
   implied area).

   * ``represented_hours`` must cover at least the simulated hours, and the periods
     together may represent at most 8760 h; hours represented by no period are
     **assumed to need zero irrigation** (fallow/off-season) and that assumption is
     reported as ``unrepresented_hours_per_year``.
   * A source result may appear once (no double counting); MPC periods must belong to
     one tenant and one field.
   * The record carries every ``source_digest``, a ``received_content_digest`` (sha256
     of the canonical JSON of the result exactly as received), the solver's upstream
     ``source_digests`` and a ``derivation_digest`` over the whole record.

   Custody: a period either carries the ``result`` inline (``caller_supplied``) or omits
   it and names a stored MPC schedule by its ``schedule_digest``; the economics route then
   loads that record from ``hourly_irrigation_mpc_schedules`` (v179) for the caller's
   tenant under RLS (``stored_tenant_record``) before deriving, keeping only a schedule
   whose field the caller can see (the hourly route's ``_field_belongs_to_tenant``, so farm
   scope applies). An unknown digest, or one of a field the caller cannot see, is refused
   with the same message. Limitation (stated, not hidden): this module does not re-run the solver, so
   an inline result is bound to the cost **as supplied**; its arithmetic is cross-checked,
   its inputs are not re-verified here (limitation ``inline_result_not_platform_verified``
   on every inline period). Only the stored path proves the schedule is one the platform
   itself produced and persisted for this tenant.

   Digest binding: the MPC ``schedule_digest`` is **recomputed** from the received
   content (``recompute_mpc_schedule_digest``, the producer's key subset and JSON
   settings). A period whose content does not hash to its digest keeps
   ``source_digest_verified: false``, its digest is listed in
   ``unverified_source_digests`` and the limitation ``inline_source_digest_unverified``
   (``stored_source_digest_not_recomputable`` for a stored record) is carried into every
   derived quantity's provenance. The digest covers only ``source_digest_covers``: the
   costed ``horizon_hours`` and ``final_depletion_mm`` lie outside it
   (``costed_fields_outside_source_digest``), and the producer's contract is left as it is
   so stored schedules keep recomputing. An inline schedule whose horizon or final depletion
   contradicts its digest-covered actions is refused (``_check_inline_mpc_horizon``); what
   cannot be checked is reported as ``caller_supplied_unverified_fields`` with the limitation
   ``inline_horizon_and_final_depletion_not_covered_by_digest``, and the period's
   ``source_content_verified`` is false. A stored record's fields were written by the
   platform's solver, so it is fully verified when its digest holds. The booster ``content_digest`` hashes the network
   request, which the result does not carry, so it is ``source_digest_not_recomputable``.
   The route also refuses an MPC schedule whose ``tenant_id`` is not the caller's
   (``LifecycleScenario.require_caller_tenant``).

2. **Bill-of-quantities hook** (``QuantityItem`` + ``UnitRate`` → ``price_quantity_items``).
   Item contract (what the earthworks track emits for cut/fill and any later producer)::

       {"item_code": "EW-CUT",          # ^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$
        "unit": "m3",                   # exact unit string; no conversion is attempted
        "quantity": 1234.5,             # > 0, finite
        "source_digest": "<64 hex>",    # digest of the design/survey result it came from
        "source_ref": "optional text"}

   Rates: ``{"item_code", "unit", "unit_price", "service_life_years", "source_ref"}``.
   Pricing is fail-closed: every item needs exactly one rate with the same code AND
   unit; duplicate rates, duplicate ``(item_code, source_digest)`` items and rates that
   price nothing are refused. Priced items become ordinary BoQ lines
   (``quantity × unit_price``, replaced at ``service_life_years``) through the same
   lifecycle cash-flow logic as quoted ``boq`` lines, and each priced line keeps its
   quantity source digest.

   Where items go (two scopes, one contract):

   * ``LifecycleScenario.shared_quantity_items`` + ``shared_unit_rates`` — design
     quantities that do not depend on the energy option (earthworks cut/fill, land
     levelling, field drainage). Priced ONCE and added to every option's capital lines
     with ``"scope": "scenario"``, so they cannot drift between options and cancel out
     of the incremental comparison exactly as they should.
   * ``SupplyOption.quantity_items`` + ``unit_rates`` — quantities specific to one
     option (e.g. a solar array's mounting earthworks); ``"scope": "option"``.

   The same ``(item_code, source_digest)`` in both scopes is refused (it would be priced
   twice). The crop ``feasibility()`` costs (``FeasibilityRequest.costs``) are
   caller-typed seasonal totals and do NOT accept quantity items; design capital belongs
   in the lifecycle scenario.

3. **Traceable result.** ``LifecycleScenario.evaluate()`` reports per option a
   ``quantity_provenance`` (``manual`` vs ``derived`` per quantity, with the derivation
   record), the ``boq_lines`` (``quoted`` vs ``quantity_item`` with digests), and a
   ``traceability_digest`` over the costed inputs. Options are compared (incremental ROI)
   only on the same water service: annual delivered volumes within one part per million
   (``same_water_service``), the precision reported as ``water_service_comparison``.
   Explicit MPC subjects and declared network fields must agree across alternatives;
   different pivots cannot size the same comparison simply because their volumes coincide.
   Inline network field identities are caller-supplied, not proof of tenant ownership.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from api.api_models import FertilizerPlanningScenario
from api.hourly_energy_aware_irrigation_mpc import SCHEMA_VERSION as MPC_SCHEMA_VERSION
from api.persisted_canonical_repositories import ExpenseScope, NutrientScope
from shared.agronomy.scheduled_depth import depth_behind_volume
from shared.farmland.lifecycle_finance import add_incremental_finance
from shared.farmland.project_cashflows import ProjectCashflows
from shared.farmland.seasonal_energy import SeasonalAllocation

EnergySource = Literal["grid", "diesel", "solar"]

# ─── ٤١. دراسة الجدوى الاقتصاديّة (هل سأربح؟) ─────────────────────


class WaterCostScenario(BaseModel):
    """Caller-supplied seasonal pumping scenario, not measured costs or ledger data."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    input_basis: Literal["synthetic", "operator_estimate"]
    source_ref: str = Field(min_length=1, max_length=512, pattern=r"\S")
    pumped_m3_per_ha: float = Field(ge=0)
    well_depth_m: float = Field(gt=0)
    pump_type: Literal["diesel", "grid", "solar"]
    pump_efficiency: float | None = Field(default=None, ge=0.1, le=1)
    diesel_price_usd_per_liter: float | None = Field(default=None, ge=0)
    diesel_kwh_per_liter: float | None = Field(default=None, gt=0)
    grid_price_usd_per_kwh: float | None = Field(default=None, ge=0)
    grid_efficiency: float | None = Field(default=None, ge=0.1, le=1)
    solar_capital_usd: float | None = Field(default=None, gt=0)
    solar_lifetime_years: int | None = Field(default=None, gt=0)
    solar_maintenance_annual_pct: float | None = Field(default=None, ge=0)
    solar_m3_per_year: float | None = Field(
        default=None,
        gt=0,
        description="Annual pumped volume in m³ at the 100 m reference depth, before dust losses.",
    )
    solar_dust_derate_pct: float | None = Field(default=None, ge=0, lt=1)

    @model_validator(mode="after")
    def require_matching_pump_inputs(self) -> WaterCostScenario:
        groups = {
            "diesel": ("pump_efficiency", "diesel_price_usd_per_liter", "diesel_kwh_per_liter"),
            "grid": ("grid_price_usd_per_kwh", "grid_efficiency"),
            "solar": (
                "solar_capital_usd",
                "solar_lifetime_years",
                "solar_maintenance_annual_pct",
                "solar_m3_per_year",
                "solar_dust_derate_pct",
            ),
        }
        for pump_type, names in groups.items():
            for name in names:
                present = getattr(self, name) is not None
                if present != (pump_type == self.pump_type):
                    raise ValueError(f"{name}: required for {pump_type}, otherwise omit")
        return self


Money = Annotated[float, Field(ge=0, le=1e15)]
Description = Annotated[str, Field(min_length=1, max_length=512, pattern=r"\S")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
ItemCode = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")]
Unit = Annotated[str, Field(min_length=1, max_length=32, pattern=r"^\S(?:.*\S)?$")]

# ─── كمّيّات سنويّة مشتقّة من محاكاة محكومة (design/simulation → quantities) ──

QUANTITY_DERIVATION_METHOD = "representative_period_scaling.v1"
HOURS_PER_YEAR = 8760  # a 365-day year; leap days are not modelled
MPC_SOURCE = "hourly_energy_aware_mpc"
NETWORK_PLAN_SOURCE = "reservoir_booster_hourly_plan"
NETWORK_PLAN_BASIS = "hourly_fixed_duty_planning"
_SUM_ABS_TOLERANCE = 1e-6  # the solvers publish volumes/energies at 6 decimals
# Two options deliver the same water service when their annual volumes agree to one part per
# million (``math.isclose``; ``abs_tol`` only matters near zero, and volumes are > 0). Exact
# equality failed equivalent options: a derived volume carries float noise from the
# annualisation (216000 m³ comes out as 216000.00000000015, ~1e-15 relative), and windows with
# the same demand but different starting depletion differ in the 6-decimal rounding of the
# published depletion (~1e-7 relative of a few-mm net demand once converted and scaled). A
# volume more than 1 ppm away (0.216 m³ of 216000) is reported as a different service.
WATER_SERVICE_REL_TOL = 1e-6
WATER_SERVICE_ABS_TOL_M3 = 1e-3


def same_water_service(volume_m3: float, baseline_m3: float) -> bool:
    """Whether two annual delivered volumes are one water service at the stated precision."""
    return math.isclose(
        volume_m3, baseline_m3, rel_tol=WATER_SERVICE_REL_TOL, abs_tol=WATER_SERVICE_ABS_TOL_M3
    )


def canonical_digest(payload: Any) -> str:
    """sha256 of canonical JSON (sorted keys, compact, no NaN/Infinity)."""
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _finite_nonnegative(value: Any, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{label}: a finite non-negative number is required")
    return float(value)


def _positive_hours(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label}: a positive whole number of simulated hours is required")
    return value


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label}: an object is required")
    return value


def _rows(value: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"{label}: a list is required")
    return [_mapping(row, f"{label}[]") for row in value]


def _text_or_none(value: Any, label: str) -> str | None:
    # Subjects are compared and hashed as keys: an object here must be a 422, not a 500.
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{label}: text or null is required")
    return value


def _agrees(total: float, declared: Any, label: str) -> None:
    declared = _finite_nonnegative(declared, label)
    if not math.isclose(total, declared, rel_tol=1e-9, abs_tol=_SUM_ABS_TOLERANCE):
        raise ValueError(f"{label}: does not equal the sum of the result's own rows")


# The producer's digest payload (hourly_energy_aware_irrigation_mpc.py, solve_…_mpc):
# these keys of the published schedule, hashed with its own JSON settings. Its
# ``required_refill_mm`` is hashed unrounded but published rounded to 6 decimals, so a
# genuine schedule whose refill target is not exact at 6 decimals does not recompute;
# that is reported as unverified, never treated as a match.
_MPC_DIGEST_KEYS = (
    "solver_version",
    "tenant_id",
    "field_id",
    "season_id",
    "initial_depletion_mm",
    "taw_mm",
    "raw_mm",
    "required_refill_mm",
    "actions",
    "objectives",
    "source_digests",
)


def recompute_mpc_schedule_digest(result: dict[str, Any]) -> str:
    """The MPC ``schedule_digest`` recomputed from the received content."""
    payload = {key: result.get(key) for key in _MPC_DIGEST_KEYS}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


# Costed fields of an MPC schedule that the digest above does NOT cover: ``horizon_hours`` is
# the scale factor's denominator and ``final_depletion_mm`` the soil-storage correction. The
# producer's digest contract is not changed (stored schedules would stop recomputing), so a
# matching digest proves only ``_MPC_DIGEST_KEYS``. For an inline schedule these two are
# checked against the digest-covered actions where that is possible
# (``_check_inline_mpc_horizon``) and are otherwise reported as caller-supplied.
_MPC_COSTED_FIELDS_OUTSIDE_DIGEST = ("final_depletion_mm", "horizon_hours")
INLINE_UNCOVERED_LIMITATION = "inline_horizon_and_final_depletion_not_covered_by_digest"
_HOUR = timedelta(hours=1)


def _aware_hour(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{label}: an ISO-8601 timestamp with a UTC offset is required")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label}: an ISO-8601 timestamp with a UTC offset is required") from exc
    if moment.tzinfo is None:
        raise ValueError(f"{label}: an ISO-8601 timestamp with a UTC offset is required")
    return moment


def _check_inline_mpc_horizon(result: dict[str, Any]) -> None:
    """Refuse an inline schedule whose uncovered fields contradict its covered content.

    What the digest-covered content can decide about the two uncovered costed fields:

    * every action (its ``hour`` is digest-covered) lies inside
      ``[horizon_start, horizon_start + horizon_hours)``;
    * ``final_depletion_mm`` does not exceed ``taw_mm`` (the solver clamps depletion at TAW);
    * when the last action is in the horizon's final hour, the solver's final depletion IS that
      action's ``depletion_after_mm`` (both follow the same hourly balance; 6-decimal rounding).

    Not decidable: the net crop demand of hours after the last action (the hourly forecast is
    not in the schedule), hence neither the exact final depletion nor a horizon that extends
    past the actions (24 h → 48 h). Those stay labelled caller-supplied, never verified.
    """
    hours = _positive_hours(result.get("horizon_hours"), "horizon_hours")
    final = _finite_nonnegative(result.get("final_depletion_mm"), "final_depletion_mm")
    taw = _finite_nonnegative(result.get("taw_mm"), "taw_mm")
    if final > taw + _SUM_ABS_TOLERANCE:
        raise ValueError("final_depletion_mm exceeds taw_mm; the solver caps depletion at TAW")
    actions = _rows(result.get("actions"), "actions")
    if not actions:
        return
    start = _aware_hour(result.get("horizon_start"), "horizon_start")
    end = start + hours * _HOUR
    timed = [(_aware_hour(a.get("hour"), "actions[].hour"), a) for a in actions]
    if any(not start <= at < end for at, _ in timed):
        raise ValueError(
            "actions[].hour: an action lies outside the horizon "
            "(horizon_start + horizon_hours); horizon_hours contradicts the actions"
        )
    last_at, last = max(timed, key=lambda pair: pair[0])
    if last_at == end - _HOUR:
        after = _finite_nonnegative(last.get("depletion_after_mm"), "actions[].depletion_after_mm")
        if not math.isclose(final, after, rel_tol=0, abs_tol=_SUM_ABS_TOLERANCE):
            raise ValueError(
                "final_depletion_mm: the last action is in the horizon's final hour, so the "
                "final depletion must equal the last action's depletion_after_mm"
            )


def _soil_storage_correction(
    result: dict[str, Any], scheduled_mm: float, water_m3: float, energy_kwh: float
) -> dict[str, Any]:
    """Net irrigation demand of an MPC window, independent of its starting depletion.

    The MPC is a refill controller: what it schedules in one short window depends on the
    root-zone depletion it started from, not only on that window's crop demand. Scaling
    the scheduled volume alone would make the annual quantity a function of the start
    state (0 m³ from a nearly full root zone, a large volume from a depleted one). The
    window's soil-water balance closes it::

        net_demand_mm = scheduled_irrigation_mm + (final_depletion_mm - initial_depletion_mm)

    i.e. the irrigation that would have left the root zone where it started. It is
    converted with the schedule's OWN ratios (m³/mm = scheduled volume / scheduled net depth,
    i.e. 10 × the irrigated area in ha over the application efficiency, so the cost is of the
    water pumped; kWh/m³ = scheduled energy / scheduled volume), so no area, efficiency or pump
    figure is assumed. ``implied_area_ha`` divides by the gross depth the schedule states. A window that irrigates nothing has no such ratios:
    if its depletion still grew, its demand cannot be expressed as a volume and it is
    refused (``window_soil_storage_change_not_annualisable``).
    """
    initial = _finite_nonnegative(result.get("initial_depletion_mm"), "initial_depletion_mm")
    final = _finite_nonnegative(result.get("final_depletion_mm"), "final_depletion_mm")
    taw = _finite_nonnegative(result.get("taw_mm"), "taw_mm")
    change = final - initial
    net_mm = scheduled_mm + change
    limitations: list[str] = []
    if abs(change) > _SUM_ABS_TOLERANCE:
        limitations.append("window_soil_storage_change_corrected")
    if net_mm < 0:
        limitations.append("window_net_demand_negative_clamped_to_zero")
        net_mm = 0.0
    if taw and final >= taw - _SUM_ABS_TOLERANCE:
        # Depletion is capped at TAW: past it the crop's demand is no longer visible.
        limitations.append("window_ended_at_taw_net_demand_underestimated")
    if scheduled_mm > 0 and water_m3 > 0:
        m3_per_mm = water_m3 / scheduled_mm
        kwh_per_m3 = energy_kwh / water_m3
    elif net_mm <= _SUM_ABS_TOLERANCE:
        m3_per_mm = kwh_per_m3 = None
        net_mm = 0.0
    else:
        raise ValueError(
            "window_soil_storage_change_not_annualisable: the window irrigates nothing but "
            f"its root-zone depletion grows by {change:.6f} mm, so its demand has no volume "
            "or energy ratio to be converted with; choose a window that irrigates"
        )
    net_water = net_mm * m3_per_mm if m3_per_mm is not None else 0.0
    gross_mm = depth_behind_volume(result) if m3_per_mm is not None else None
    return {
        "method": "net_demand = scheduled_mm + (final_depletion_mm - initial_depletion_mm)",
        "initial_depletion_mm": initial,
        "final_depletion_mm": final,
        "storage_change_mm": change,
        "scheduled_irrigation_mm": scheduled_mm,
        "net_demand_mm": net_mm,
        "m3_per_mm": m3_per_mm,
        "implied_area_ha": water_m3 / gross_mm / 10.0 if gross_mm else None,
        "kwh_per_m3": kwh_per_m3,
        "net_demand_water_m3": net_water,
        "net_demand_energy_kwh": net_water * kwh_per_m3 if kwh_per_m3 is not None else 0.0,
        "limitations": limitations,
    }


def _mpc_period_totals(result: dict[str, Any], source_digest: str) -> dict[str, Any]:
    """Quantities of one hourly energy-aware MPC schedule, read from its own fields."""
    if result.get("schema_version") != MPC_SCHEMA_VERSION:
        raise ValueError(f"source result is not a {MPC_SCHEMA_VERSION} schedule")
    if result.get("schedule_digest") != source_digest:
        raise ValueError("source_digest does not match the schedule's schedule_digest")
    if result.get("status") == "blocked" or result.get("decision") == "blocked":
        raise ValueError("a blocked schedule carries no quantities")
    simulated_hours = _positive_hours(result.get("horizon_hours"), "horizon_hours")
    actions = _rows(result.get("actions"), "actions")
    if len(actions) > simulated_hours:
        raise ValueError("actions: more actions than simulated hours")
    water = math.fsum(
        _finite_nonnegative(a.get("irrigation_volume_m3"), "actions[].irrigation_volume_m3")
        for a in actions
    )
    energy = math.fsum(
        _finite_nonnegative(a.get("expected_energy_kwh"), "actions[].expected_energy_kwh")
        for a in actions
    )
    depth = math.fsum(
        _finite_nonnegative(a.get("irrigation_depth_mm"), "actions[].irrigation_depth_mm")
        for a in actions
    )
    _agrees(water, result.get("scheduled_volume_m3"), "scheduled_volume_m3")
    _agrees(depth, result.get("scheduled_irrigation_mm"), "scheduled_irrigation_mm")
    objectives = _mapping(result.get("objectives"), "objectives")
    _agrees(energy, objectives.get("j2_total_energy_kwh"), "objectives.j2_total_energy_kwh")
    declared_limitations = result.get("limitations") or []
    if not isinstance(declared_limitations, list):
        raise ValueError("limitations: a list is required")
    limitations = [f"source:{item}" for item in declared_limitations]
    if result.get("status") != "verified":
        limitations.append("source_schedule_not_verified")
    storage = _soil_storage_correction(result, depth, water, energy)
    limitations.extend(storage.pop("limitations"))
    upstream = result.get("source_digests")
    return {
        # The digest named in the cost must be the digest OF the costed content. It proves
        # ``source_digest_covers`` only; the costed fields outside it are listed beside it.
        "source_digest_verified": recompute_mpc_schedule_digest(result) == source_digest,
        "source_digest_covers": list(_MPC_DIGEST_KEYS),
        "costed_fields_outside_source_digest": list(_MPC_COSTED_FIELDS_OUTSIDE_DIGEST),
        "simulated_hours": simulated_hours,
        "simulated_water_m3": water,
        "simulated_energy_kwh": energy,
        "annualisable_water_m3": storage["net_demand_water_m3"],
        "annualisable_energy_kwh": storage["net_demand_energy_kwh"],
        "soil_storage_correction": storage,
        "energy_scope": "irrigation_capability_specific_energy",
        "subject": {
            name: _text_or_none(result.get(name), name)
            for name in (
                "tenant_id",
                "field_id",
                "season_id",
                "horizon_start",
                "solver_version",
                "status",
            )
        },
        "upstream_source_digests": dict(upstream) if isinstance(upstream, dict) else {},
        "limitations": limitations,
    }


def _network_plan_field_id(result: dict[str, Any]) -> str | None:
    """Use the producer's selected machine identity, including its legacy pivot alias.

    This is a declared subject in an inline result, not a tenant-owned record. A
    pump-only result may have no selected machine: do not infer a field from a
    pipe node, source label, or equal volume.
    """
    fields: set[str] = set()
    for key in ("selected_machines", "selected_pivots"):
        if key not in result:
            continue
        for machine in _rows(result[key], key):
            field = _text_or_none(machine.get("field_id"), f"{key}[].field_id")
            if not field or not field.strip():
                raise ValueError(f"{key}[].field_id: a selected machine needs a field")
            fields.add(field)
    if len(fields) > 1:
        raise ValueError("a network plan must identify one declared field")
    if "selected_machines" in result and "selected_pivots" in result:
        machines = result["selected_machines"]
        pivots = result["selected_pivots"]
        # The producer emits the pivot alias as a subset of the same machine metrics.
        # Legacy field-only payloads may omit system_type, so do not infer their type.
        alias_mismatch = any(
            pivot not in machines or pivot.get("system_type") not in (None, "center_pivot")
            for pivot in pivots
        )
        missing_pivot = any(
            machine not in pivots
            for machine in machines
            if machine.get("system_type") == "center_pivot"
        )
        if alias_mismatch or missing_pivot:
            raise ValueError("selected_pivots: alias does not match selected_machines")
    return next(iter(fields), None)


def _network_plan_period_totals(result: dict[str, Any], source_digest: str) -> dict[str, Any]:
    """Quantities of the hourly fixed-duty plan inside a reservoir/booster result."""
    if result.get("content_digest") != source_digest:
        raise ValueError("source_digest does not match the result's content_digest")
    if str(result.get("status")) not in {"pass", "degraded"}:
        raise ValueError("a failed or incomplete network result carries no quantities")
    balance = result.get("reservoir_balance")
    plan = balance.get("hourly_scenario") if isinstance(balance, dict) else None
    if not isinstance(plan, dict) or plan.get("basis") != NETWORK_PLAN_BASIS:
        raise ValueError("reservoir_balance.hourly_scenario: an hourly fixed-duty plan is required")
    hours = _rows(plan.get("hours"), "hourly_scenario.hours")
    if not hours:
        raise ValueError("hourly_scenario.hours: at least one simulated hour is required")
    water = math.fsum(
        _finite_nonnegative(h.get("delivered_m3"), "hours[].delivered_m3") for h in hours
    )
    energy = math.fsum(
        _finite_nonnegative(h.get("energy_used_kwh"), "hours[].energy_used_kwh") for h in hours
    )
    field_id = _network_plan_field_id(result)
    limitations = ["booster_energy_only_excludes_well_pumping"]
    if field_id is None:
        limitations.append("network_field_identity_unavailable")
    if plan.get("status") != "demand_met":
        limitations.append("source_plan_unmet_demand")
    if str(result.get("status")) != "pass":
        limitations.append("source_network_result_degraded")
    return {
        # content_digest hashes the network REQUEST, which the result does not carry.
        "source_digest_verified": None,
        "source_digest_covers": None,
        "costed_fields_outside_source_digest": None,
        "simulated_hours": len(hours),
        "simulated_water_m3": water,
        "simulated_energy_kwh": energy,
        # Demand-driven fixed-duty plan: the reservoir buffers the well, not the root
        # zone, so delivered water is the demand itself and needs no storage correction.
        "annualisable_water_m3": water,
        "annualisable_energy_kwh": energy,
        "soil_storage_correction": None,
        "energy_scope": "booster_pump_only",
        "subject": {
            "field_id": field_id,
            "plan_source_ref": _text_or_none(plan.get("source_ref"), "hourly_scenario.source_ref"),
            "start_at": _text_or_none(hours[0].get("at"), "hours[].at"),
            "status": str(result.get("status")),
        },
        "upstream_source_digests": {},
        "limitations": limitations,
    }


_PERIOD_READERS = {MPC_SOURCE: _mpc_period_totals, NETWORK_PLAN_SOURCE: _network_plan_period_totals}


class RepresentativePeriod(BaseModel):
    """One simulated window and the share of the year it stands for.

    ``result`` inline = the caller supplied the solver output (custody
    ``caller_supplied``). Omitted = a reference to the tenant's stored MPC schedule with
    that ``schedule_digest``; the route resolves it under RLS before evaluation (custody
    ``stored_tenant_record``).
    """

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    source_kind: Literal["hourly_energy_aware_mpc", "reservoir_booster_hourly_plan"]
    source_digest: Digest
    source_ref: Description
    represented_hours_per_year: int = Field(ge=1, le=HOURS_PER_YEAR)
    result: dict[str, Any] | None = None
    _custody: str = PrivateAttr(default="caller_supplied")

    @model_validator(mode="after")
    def stored_reference_is_an_mpc_schedule(self) -> RepresentativePeriod:
        if self.result is None and self.source_kind != MPC_SOURCE:
            raise ValueError(
                "result: required for reservoir_booster_hourly_plan (only MPC schedules are "
                "stored and can be referenced by digest)"
            )
        return self

    @property
    def custody(self) -> str:
        return self._custody

    def attach_stored(self, payload: dict[str, Any]) -> None:
        self.result = payload
        self._custody = "stored_tenant_record"


def _custody_limitations(custody: str, digest_verified: bool | None) -> list[str]:
    """What the platform did NOT verify about a period's source, stated in the record."""
    limitations = []
    if custody == "caller_supplied":
        # Arithmetic is cross-checked; the solver's inputs are not re-run here.
        limitations.append("inline_result_not_platform_verified")
    if digest_verified is False:
        limitations.append(
            "inline_source_digest_unverified"
            if custody == "caller_supplied"
            else "stored_source_digest_not_recomputable"
        )
    elif digest_verified is None:
        limitations.append("source_digest_not_recomputable")
    return limitations


def _tenant_key(value: Any) -> str:
    text = str(value).strip()
    try:
        return str(UUID(text))
    except ValueError:
        return text


def derive_annual_quantities(periods: list[RepresentativePeriod]) -> dict[str, Any]:
    """Scale simulated windows to a year (``representative_period_scaling.v1``)."""
    if len({p.source_digest for p in periods}) != len(periods):
        raise ValueError("a source result may represent only one period (no double counting)")
    represented = sum(p.represented_hours_per_year for p in periods)
    if represented > HOURS_PER_YEAR:
        raise ValueError(f"periods represent {represented} h, more than a {HOURS_PER_YEAR} h year")
    rows = []
    limitations: list[str] = []
    for period in periods:
        inline_mpc = period.source_kind == MPC_SOURCE and period.custody == "caller_supplied"
        totals = _PERIOD_READERS[period.source_kind](period.result, period.source_digest)
        if inline_mpc:  # after the reader: its refusals (blocked, schema, digest) come first
            _check_inline_mpc_horizon(period.result)
        # Fully verified = the digest holds AND nothing costed lies outside it unchecked. A
        # stored record's uncovered fields were written by the platform's own solver (custody);
        # an inline schedule's are the caller's, so it is never fully verified.
        content_verified = (
            None
            if totals["source_digest_verified"] is None
            else bool(totals["source_digest_verified"]) and not inline_mpc
        )
        simulated = totals["simulated_hours"]
        if period.represented_hours_per_year < simulated:
            raise ValueError("represented_hours_per_year must cover at least the simulated hours")
        hours = period.represented_hours_per_year
        rows.append(
            {
                "source_kind": period.source_kind,
                "source_digest": period.source_digest,
                "source_custody": period.custody,
                "received_content_digest": canonical_digest(period.result),
                "source_ref": period.source_ref,
                **totals,
                "source_content_verified": content_verified,
                "represented_hours_per_year": hours,
                "scale_factor": hours / simulated,
                "annual_water_m3": totals["annualisable_water_m3"] * hours / simulated,
                "annual_energy_kwh": totals["annualisable_energy_kwh"] * hours / simulated,
            }
        )
        limitations.extend(totals["limitations"])
        limitations.extend(_custody_limitations(period.custody, totals["source_digest_verified"]))
        if inline_mpc:
            limitations.append(INLINE_UNCOVERED_LIMITATION)
    subjects = {
        (r["subject"]["tenant_id"], r["subject"]["field_id"])
        for r in rows
        if r["source_kind"] == MPC_SOURCE
    }
    if len(subjects) > 1:
        raise ValueError("MPC periods must belong to one tenant and one field")
    fields = {r["subject"]["field_id"] for r in rows if r["subject"].get("field_id") is not None}
    if len(fields) > 1:
        raise ValueError("simulation periods must belong to one declared field")
    unrepresented = HOURS_PER_YEAR - represented
    if unrepresented:
        limitations.append("unrepresented_hours_assumed_zero_irrigation")
    record = {
        "method": QUANTITY_DERIVATION_METHOD,
        "hours_per_year": HOURS_PER_YEAR,
        "formula": "sum(annualisable_q * represented_hours / simulated_hours)",
        "periods": rows,
        "represented_hours_per_year": represented,
        "unrepresented_hours_per_year": unrepresented,
        "unrepresented_hours_basis": "assumed_zero_irrigation",
        "annual_water_m3": math.fsum(r["annual_water_m3"] for r in rows),
        "annual_energy_kwh": math.fsum(r["annual_energy_kwh"] for r in rows),
        "source_digests": [r["source_digest"] for r in rows],
        "unverified_source_digests": [
            r["source_digest"] for r in rows if r["source_digest_verified"] is not True
        ],
        # Inline MPC schedules: costed fields their digest does not cover, as the caller sent them.
        "caller_supplied_unverified_fields": {
            r["source_digest"]: r["costed_fields_outside_source_digest"]
            for r in rows
            if r["source_kind"] == MPC_SOURCE and r["source_custody"] == "caller_supplied"
        },
        "limitations": sorted(set(limitations)),
    }
    return {**record, "derivation_digest": canonical_digest(record)}


class QuantityDerivation(BaseModel):
    """``derived_from``: governed simulation results + the annualisation applied to them."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    method: Literal["representative_period_scaling.v1"]
    periods: list[RepresentativePeriod] = Field(min_length=1, max_length=12)
    _record: dict[str, Any] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def derive(self) -> QuantityDerivation:
        if not self.stored_digests():
            self._record = derive_annual_quantities(self.periods)
        return self

    def stored_digests(self) -> list[str]:
        """Digests of stored schedules still to be resolved before derivation."""
        return [p.source_digest for p in self.periods if p.result is None]

    def attach_stored(self, payloads: dict[str, dict[str, Any]]) -> None:
        """Resolve stored references with the tenant's own records, then derive."""
        for period in self.periods:
            if period.result is None:
                payload = payloads.get(period.source_digest)
                if payload is None:
                    raise ValueError(
                        f"derived_from: no stored schedule {period.source_digest} for this tenant"
                    )
                period.attach_stored(payload)
        self._record = derive_annual_quantities(self.periods)

    @property
    def record(self) -> dict[str, Any]:
        if not self._record:
            raise ValueError("derived_from: stored schedule references are not resolved yet")
        return self._record


# ─── خطّاف جدول الكمّيّات (Bill-of-quantities hook) ─────────────────────────


class DesignSpecification(BaseModel):
    """Declared specification version. Does not confer engineering approval."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    reference: Description
    revision: Description
    document_digest: Digest


class QuantityItem(BaseModel):
    """A design quantity (e.g. earthworks cut/fill) carrying the digest of its source."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    item_code: ItemCode
    unit: Unit
    quantity: float = Field(gt=0, le=1e12)
    source_digest: Digest
    source_ref: Description | None = None
    specification: DesignSpecification | None = None


class UnitRate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    item_code: ItemCode
    unit: Unit
    unit_price: Money
    service_life_years: int = Field(ge=1, le=200)
    source_ref: Description


def price_quantity_items(
    items: list[QuantityItem], rates: list[UnitRate], scope: str = "option"
) -> list[dict[str, Any]]:
    """Price design quantities with explicit unit rates; fail closed on any gap."""
    by_code: dict[str, UnitRate] = {}
    for rate in rates:
        if rate.item_code in by_code:
            raise ValueError(f"unit_rates: duplicate rate for {rate.item_code}")
        by_code[rate.item_code] = rate
    seen: set[tuple[str, str]] = set()
    lines = []
    for item in items:
        key = (item.item_code, item.source_digest)
        if key in seen:
            raise ValueError(f"quantity_items: {item.item_code} repeated for one source digest")
        seen.add(key)
        rate = by_code.get(item.item_code)
        if rate is None:
            raise ValueError(f"quantity_items: no unit rate for {item.item_code}")
        if rate.unit != item.unit:
            raise ValueError(
                f"quantity_items: {item.item_code} is in {item.unit!r} but its rate is per "
                f"{rate.unit!r}; no unit conversion is assumed"
            )
        lines.append(
            {
                "basis": "quantity_item",
                "scope": scope,
                "item": item.item_code,
                "item_code": item.item_code,
                "unit": item.unit,
                "quantity": item.quantity,
                "unit_price": rate.unit_price,
                "service_life_years": rate.service_life_years,
                "amount": item.quantity * rate.unit_price,
                **(
                    {"specification": item.specification.model_dump()} if item.specification else {}
                ),
                "quantity_source_digest": item.source_digest,
                "quantity_source_ref": item.source_ref,
                "rate_source_ref": rate.source_ref,
            }
        )
    unused = sorted(set(by_code) - {item.item_code for item in items})
    if unused:
        raise ValueError(f"unit_rates: rates that price no quantity item: {unused}")
    return lines


class QuotedItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    item: Description
    unit: Description
    quantity: float = Field(gt=0, le=1e12)
    unit_price: Money
    service_life_years: int = Field(ge=1, le=200)
    specification: DesignSpecification | None = None


_ANNUAL_QUANTITIES = ("annual_delivered_m3", "annual_energy_kwh")


class SupplyOption(BaseModel):
    """Annual water/energy are either manual inputs or ``derived_from`` a simulation."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    source: EnergySource
    source_ref: Description
    boq: list[QuotedItem] = Field(default_factory=list, max_length=100)
    quantity_items: list[QuantityItem] = Field(default_factory=list, max_length=500)
    unit_rates: list[UnitRate] = Field(default_factory=list, max_length=500)
    annual_maintenance: Money
    annual_delivered_m3: float | None = Field(default=None, gt=0, le=1e12)
    annual_energy_kwh: float | None = Field(default=None, gt=0, le=1e12)
    derived_from: QuantityDerivation | None = None
    energy_price_per_kwh: Money
    _quantities: dict[str, float] = PrivateAttr(default_factory=dict)
    _provenance: dict[str, Any] = PrivateAttr(default_factory=dict)
    _lines: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def resolve_quantities_and_lines(self) -> SupplyOption:
        manual = [name for name in _ANNUAL_QUANTITIES if getattr(self, name) is not None]
        if self.derived_from is not None and manual:
            raise ValueError(
                f"{', '.join(manual)}: conflicts with derived_from; supply manual annual "
                "quantities or a derivation, not both"
            )
        if self.derived_from is None or not self.derived_from.stored_digests():
            self._resolve_quantities()
        quoted = [
            {
                "basis": "quoted",
                **i.model_dump(exclude_none=True),
                "amount": i.quantity * i.unit_price,
            }
            for i in self.boq
        ]
        self._lines = quoted + price_quantity_items(self.quantity_items, self.unit_rates)
        if not self._lines:
            raise ValueError("boq or quantity_items: at least one capital line is required")
        return self

    def attach_stored(self, payloads: dict[str, dict[str, Any]]) -> None:
        if self.derived_from is not None and self.derived_from.stored_digests():
            self.derived_from.attach_stored(payloads)
            self._resolve_quantities()

    def _resolve_quantities(self) -> None:
        if self.derived_from is not None:
            record = self.derived_from.record
            derived = {
                "annual_delivered_m3": record["annual_water_m3"],
                "annual_energy_kwh": record["annual_energy_kwh"],
            }
            for name, value in derived.items():
                if not 0 < value <= 1e12:
                    raise ValueError(
                        f"derived_from: derived {name} must be positive; a schedule that "
                        "irrigates nothing cannot size a supply option"
                    )
            basis = {
                "basis": "derived",
                "method": record["method"],
                "derivation_digest": record["derivation_digest"],
                "source_digests": record["source_digests"],
                "unverified_source_digests": record["unverified_source_digests"],
                "caller_supplied_unverified_fields": record["caller_supplied_unverified_fields"],
                "limitations": record["limitations"],
            }
            self._quantities = derived
            self._provenance = {
                **{name: {**basis, "value": derived[name]} for name in _ANNUAL_QUANTITIES},
                "derivation": record,
            }
        else:
            manual = [name for name in _ANNUAL_QUANTITIES if getattr(self, name) is not None]
            missing = [name for name in _ANNUAL_QUANTITIES if name not in manual]
            if missing:
                raise ValueError(f"{', '.join(missing)}: required unless derived_from is supplied")
            self._quantities = {name: getattr(self, name) for name in _ANNUAL_QUANTITIES}
            self._provenance = {
                **{
                    name: {"basis": "manual", "value": self._quantities[name]}
                    for name in _ANNUAL_QUANTITIES
                },
                "derivation": None,
            }

    @property
    def delivered_m3(self) -> float:
        return self.resolved_quantities["annual_delivered_m3"]

    @property
    def energy_kwh(self) -> float:
        return self.resolved_quantities["annual_energy_kwh"]

    @property
    def resolved_quantities(self) -> dict[str, float]:
        if not self._quantities:
            raise ValueError("derived_from: stored schedule references are not resolved yet")
        return self._quantities

    @property
    def capital_lines(self) -> list[dict[str, Any]]:
        return self._lines

    @property
    def quantity_provenance(self) -> dict[str, Any]:
        return self._provenance

    def assumptions(self) -> dict[str, Any]:
        """Costed inputs with the resolved annual quantities (simulation payloads excluded)."""
        data = self.model_dump(
            exclude={"derived_from", "quantity_items", "unit_rates"}, exclude_none=True
        )
        data.update(self.resolved_quantities)
        if self.quantity_items:
            data["quantity_items"] = [
                i.model_dump(exclude={"specification"} if i.specification is None else set())
                for i in self.quantity_items
            ]
            data["unit_rates"] = [r.model_dump() for r in self.unit_rates]
        return data


class LifecycleScenario(BaseModel):
    """Constant-price scenario, equal delivered water required to compare options.

    "Equal" is ``same_water_service``: annual volumes within one part per million.
    Explicit MPC subjects and declared network fields must agree across the alternatives.
    """

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    currency: str = Field(pattern="^[A-Z]{3}$")
    horizon_years: int = Field(ge=1, le=100)
    discount_rate: float = Field(ge=0, le=1)
    baseline: EnergySource
    seasonal_allocation: SeasonalAllocation | None = None
    project_cashflows: ProjectCashflows | None = None
    options: list[SupplyOption] = Field(min_length=3, max_length=3)
    # Optional binding for field-workspace consumers; generic/manual clients omit it.
    expected_mpc_field_id: str | None = Field(default=None, min_length=1, pattern=r"\S")
    # Option-independent design quantities (earthworks cut/fill): priced once, costed
    # in every option.
    shared_quantity_items: list[QuantityItem] = Field(default_factory=list, max_length=500)
    shared_unit_rates: list[UnitRate] = Field(default_factory=list, max_length=500)
    _shared_lines: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def sources_unique(self):
        if self.project_cashflows is not None:
            self.project_cashflows.check_scope(self.currency, self.horizon_years)
        if len({o.source for o in self.options}) != 3:
            raise ValueError("all three distinct power sources are required")
        self._shared_lines = price_quantity_items(
            self.shared_quantity_items, self.shared_unit_rates, scope="scenario"
        )
        shared = {(i.item_code, i.source_digest) for i in self.shared_quantity_items}
        for option in self.options:
            twice = shared & {(i.item_code, i.source_digest) for i in option.quantity_items}
            if twice:
                raise ValueError(
                    f"quantity_items: {sorted(code for code, _ in twice)} are both shared and "
                    f"in the {option.source} option; each design quantity is priced once"
                )
        self._require_common_mpc_subject()
        return self

    def stored_schedule_digests(self) -> list[str]:
        """Stored MPC schedule digests the options reference without an inline result."""
        return sorted(
            {d for o in self.options if o.derived_from for d in o.derived_from.stored_digests()}
        )

    def attach_stored_schedules(self, payloads: dict[str, dict[str, Any]]) -> None:
        """Bind stored references to the tenant's records (``{schedule_digest: payload}``)."""
        for option in self.options:
            option.attach_stored(payloads)
        self._require_common_mpc_subject()

    def _require_common_mpc_subject(self) -> None:
        """Check known subjects, including after resolving stored MPC references."""
        subjects = {
            (
                _text_or_none(period.result.get("tenant_id"), "tenant_id"),
                _text_or_none(period.result.get("field_id"), "field_id"),
            )
            for option in self.options
            if option.derived_from is not None
            for period in option.derived_from.periods
            if period.source_kind == MPC_SOURCE and period.result is not None
        }
        if len(subjects) > 1:
            raise ValueError(
                "MPC periods must belong to one tenant and one field across lifecycle options"
            )
        fields = {field for _, field in subjects if field is not None}
        for option in self.options:
            if option.derived_from is None:
                continue
            for period in option.derived_from.periods:
                if period.source_kind == NETWORK_PLAN_SOURCE and period.result is not None:
                    field = _network_plan_field_id(period.result)
                    if field is not None:
                        fields.add(field)
        if len(fields) > 1:
            raise ValueError(
                "simulation periods must belong to one declared field across lifecycle options"
            )
        if self.expected_mpc_field_id is not None:
            if any(field != self.expected_mpc_field_id for _, field in subjects):
                raise ValueError("MPC periods do not belong to expected_mpc_field_id")
            if not subjects and not self.stored_schedule_digests():
                raise ValueError("expected_mpc_field_id requires an MPC period")

    def require_caller_tenant(self, tenant_id: str) -> None:
        """Refuse an MPC schedule (inline or stored) that names another tenant."""
        caller = _tenant_key(tenant_id)
        for option in self.options:
            if option.derived_from is None:
                continue
            for period in option.derived_from.periods:
                if period.source_kind != MPC_SOURCE or period.result is None:
                    continue
                if _tenant_key(period.result.get("tenant_id")) != caller:
                    raise ValueError(
                        f"derived_from: schedule {period.source_digest} belongs to another "
                        "tenant; only the caller's own schedules can size a cost"
                    )

    def evaluate(self):
        results = []
        for o in self.options:
            lines = deepcopy(o.capital_lines + self._shared_lines)
            capex = sum(line["quantity"] * line["unit_price"] for line in lines)
            opex = o.annual_maintenance + o.energy_kwh * o.energy_price_per_kwh
            discounted = capex
            replacements = 0.0
            annual_costs = []
            for year in range(1, self.horizon_years + 1):
                # Replace at end of useful life only if another service year follows.
                renewal = sum(
                    line["quantity"] * line["unit_price"]
                    for line in lines
                    if year < self.horizon_years and year % line["service_life_years"] == 0
                )
                annual_costs.append(opex + renewal)
                replacements += renewal
                discounted += (opex + renewal) / (1 + self.discount_rate) ** year
            # Discount numerator and delivered water at identical year ends.
            present_volume = math.fsum(
                o.delivered_m3 / (1 + self.discount_rate) ** year
                for year in range(1, self.horizon_years + 1)
            )
            levelized = discounted / present_volume if present_volume > 0 else None
            assumptions = o.assumptions()
            provenance = deepcopy(o.quantity_provenance)
            results.append(
                {
                    "source": o.source,
                    "assumptions": assumptions,
                    "capex": capex,
                    "annual_opex": opex,
                    "annual_costs": annual_costs,
                    "replacement_total": replacements,
                    "undiscounted_cost": capex + replacements + opex * self.horizon_years,
                    "discounted_cost": discounted,
                    "levelized_supply_cost_per_delivered_m3": (
                        levelized if levelized is not None and math.isfinite(levelized) else None
                    ),
                    "quantity_provenance": provenance,
                    "boq_lines": lines,
                    "traceability_digest": canonical_digest(
                        {
                            "source": o.source,
                            "assumptions": assumptions,
                            "quantity_provenance": provenance,
                            "boq_lines": lines,
                        }
                    ),
                }
            )

        def declared_energy_scopes(row):
            derivation = row["quantity_provenance"]["derivation"]
            if not derivation:
                return set()
            return {period["energy_scope"] for period in derivation["periods"]}

        base = next(r for r in results if r["source"] == self.baseline)
        base_scopes = declared_energy_scopes(base)
        for row in results:
            scopes = declared_energy_scopes(row)
            # Equal water does not establish an equal pumping-energy boundary.
            if (
                len(base_scopes) > 1
                or len(scopes) > 1
                or (base_scopes and scopes and base_scopes != scopes)
            ):
                energy_comparison = "different_or_mixed_scope"
            elif not base_scopes or not scopes:
                energy_comparison = "manual_scope_unverified"
            else:
                energy_comparison = "same_declared_scope"
            row["energy_scope_comparison"] = energy_comparison
            same = same_water_service(
                row["assumptions"]["annual_delivered_m3"],
                base["assumptions"]["annual_delivered_m3"],
            )
            row["comparable_water_service"] = same
        report = {
            "currency": self.currency,
            "horizon_years": self.horizon_years,
            "discount_rate": self.discount_rate,
            "baseline": self.baseline,
            "basis": "quoted_scenario_constant_annual_service",
            "includes_terminal_salvage": False,
            "water_service_comparison": {
                "quantity": "annual_delivered_m3",
                "method": "math.isclose",
                "rel_tol": WATER_SERVICE_REL_TOL,
                "abs_tol_m3": WATER_SERVICE_ABS_TOL_M3,
            },
            "options": results,
            "shared_boq_lines": deepcopy(self._shared_lines),
        }
        # The option digest identifies its sources. Bind the comparison context separately.
        add_incremental_finance(report)
        if self.seasonal_allocation is not None:
            report["seasonal_energy"] = self.seasonal_allocation.evaluate(
                self.options, self.currency
            )
        if self.project_cashflows is not None:
            report["project_cashflows"] = self.project_cashflows.evaluate(report)
        report["evaluation_digest"] = canonical_digest({"schema": "lcc.v1", "report": report})
        return report


class FertilizerCostScenario(BaseModel):
    """Quote one hypothetical fertilizer product, not a field prescription or a booked cost."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    planning: FertilizerPlanningScenario
    currency: str = Field(pattern="^[A-Z]{3}$")
    unit_price_per_kg: float = Field(ge=0)
    quote_ref: str = Field(min_length=1, max_length=500, pattern=r"\S")


class EarthworksDesignPlane(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    reference_x: float
    reference_y: float
    reference_elevation_m: float
    main_slope_pct: float
    cross_slope_pct: float
    main_axis_azimuth_deg: float = Field(ge=0, lt=360)
    crs: str = Field(min_length=1, max_length=64)
    vertical_datum: Description


EarthworksVertex = Annotated[list[float], Field(min_length=2, max_length=2)]
EarthworksRing = Annotated[list[EarthworksVertex], Field(min_length=3, max_length=256)]


class EarthworksSurvey(BaseModel):
    """Explicit survey and design inputs shared by a manual quote and a field preview."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    input_basis: Literal["synthetic", "caller_supplied"]
    survey_ref: Description
    survey_csv: str = Field(min_length=1, max_length=500_000)
    plane: EarthworksDesignPlane
    cell_size_m: float = Field(ge=0.01, le=10_000)
    search_radius_m: float = Field(ge=0.01, le=10_000)
    min_points_per_cell: int = Field(ge=1, le=5000)
    exclude_flagged_outliers: bool
    on_grade_tolerance_m: float | None = Field(default=None, ge=0)


class EarthworksCostScenario(EarthworksSurvey):
    """Caller-supplied RTK design quote; neither a field record nor an approval."""

    boundary_crs: str = Field(min_length=1, max_length=64)
    outer: EarthworksRing
    holes: list[EarthworksRing] = Field(default_factory=list, max_length=16)
    currency: str = Field(pattern="^[A-Z]{3}$")
    unit_rates: list[UnitRate] = Field(max_length=2)


class SectionLine(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    start: EarthworksVertex
    end: EarthworksVertex
    interval_m: float = Field(gt=0)
    half_width_m: float = Field(gt=0)

    @model_validator(mode="after")
    def bounded_profile(self):
        length = math.dist(self.start, self.end)
        if (
            not length
            or (2 + length / self.interval_m) * (3 + 2 * self.half_width_m / self.interval_m) > 5000
        ):
            raise ValueError("invalid or excessive section request")
        return self


class LevellingDesign(EarthworksSurvey):
    """Field boundary comes exclusively from the caller's visible field row."""

    field_id: str = Field(min_length=1, max_length=128, pattern=r"^[^\s\x00]+$")
    expected_geometry_version: int | None = Field(default=None, ge=1)
    swell_pct: float | None = Field(default=None, ge=0)
    shrink_pct: float | None = Field(default=None, ge=0, lt=100)
    topsoil_strip_depth_m: float | None = Field(default=None, gt=0)
    topsoil_scope: Literal["worked_cells", "measured_boundary"] | None = None
    section: SectionLine | None = None

    @model_validator(mode="after")
    def validate_design(self):
        if (self.topsoil_strip_depth_m is None) != (self.topsoil_scope is None):
            raise ValueError("topsoil strip depth and scope must be supplied together")
        if not re.fullmatch(r"EPSG:32[67](0[1-9]|[1-5][0-9]|60)", self.plane.crs):
            raise ValueError("the field design requires a WGS84 UTM zone in metres")
        return self


class FieldLevellingRequest(BaseModel):
    """Mutually exclusive with a crop budget. No fabricated yield or prices."""

    model_config = ConfigDict(extra="forbid")
    levelling_design: LevellingDesign


def resolve_budget(costs: dict[str, float] | None, total_cost: float | None) -> float | None:
    """Validate the net budget and reconcile redundant totals within one float ULP."""
    if total_cost is not None and (not math.isfinite(total_cost) or total_cost < 0):
        raise ValueError("total cost must be finite and nonnegative")
    if not costs:
        return total_cost
    if not all(math.isfinite(value) for value in costs.values()):
        raise ValueError("budget lines must be finite")
    try:
        detailed_total = math.fsum(costs.values())
    except OverflowError as exc:
        raise ValueError("budget total is outside the numeric range") from exc
    if detailed_total < 0:
        raise ValueError("net detailed budget must be nonnegative")
    if total_cost is not None and abs(detailed_total - total_cost) > max(
        math.ulp(detailed_total), math.ulp(total_cost)
    ):
        raise ValueError("total cost must match the sum of the detailed costs")
    return detailed_total


def validate_budget(area, yield_rate, price, costs, total):
    """Use one expense basis and check intermediate values before rounding."""
    try:
        hectares = _finite_nonnegative(area, "area_ha")
        if not hectares:
            raise ValueError("positive area required")
        harvest = hectares * _finite_nonnegative(yield_rate, "yield_t_per_ha")
        revenue = _finite_nonnegative(harvest * _finite_nonnegative(price, "price"), "revenue")
        if costs is not None and not isinstance(costs, dict):
            raise ValueError("invalid cost breakdown")
        cost = resolve_budget(costs, total)
        if cost is not None and revenue and not math.isfinite((revenue - cost) / revenue * 100):
            raise ValueError("nonfinite margin")
        return cost
    except OverflowError as exc:
        raise ValueError("budget overflow") from exc


class FeasibilityRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    area_ha: float
    yield_t_per_ha: float
    price_per_t: float
    costs: dict[str, float] | None = Field(
        default=None, description="Finite signed budget lines with a nonnegative net total."
    )
    total_cost: float | None = Field(
        default=None,
        description="Nonnegative budget total. If detailed costs are also supplied, it must match their sum.",
    )
    water_cost_scenario: WaterCostScenario | None = None
    lifecycle_scenario: LifecycleScenario | None = None
    expected_lifecycle_digest: Digest | None = None
    expected_feasibility_digest: Digest | None = None
    include_feasibility_digest: bool = Field(default=False, strict=True)
    expense_scope: ExpenseScope | None = None
    nutrient_scope: NutrientScope | None = None
    fertilizer_cost_scenario: FertilizerCostScenario | None = None
    earthworks_cost_scenario: EarthworksCostScenario | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_mixed_design(cls, data):
        # This legacy model ignores unknown keys. Never fall back to a budget
        # when validation of a field-bound survey failed.
        if isinstance(data, dict) and "levelling_design" in data:
            raise ValueError("field levelling and budget are separate requests")
        return data

    @model_validator(mode="after")
    def require_comparable_inputs(self):
        validate_budget(
            self.area_ha, self.yield_t_per_ha, self.price_per_t, self.costs, self.total_cost
        )
        if self.expected_lifecycle_digest is not None and self.lifecycle_scenario is None:
            raise ValueError("lifecycle digest requires a lifecycle scenario")
        if self.nutrient_scope and self.expense_scope:
            if self.nutrient_scope.field_id != self.expense_scope.field_id:
                raise ValueError("different fields in season scopes")
        return self
