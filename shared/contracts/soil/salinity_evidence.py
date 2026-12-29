"""Owner salinity rules shared by the platform and the read-only advisor (ADR-0062)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from typing import Any

SALINITY_CRITICAL_ECE = 8.0

# أقصى عمر للتحليل ليُعَدّ «حديثاً» (يوم). ≥ هذا العمر ⇒ غير موثوق زمنيّاً.
MAX_AGE_DAYS = 365
# أدنى ثقة (٠..١) في التحليل ليُعتمَد. < هذا ⇒ غير موثوق.
MIN_CONFIDENCE = 0.8
# The surface layer: a sample taken from 0 cm and no deeper than this (FAO GSASmap maps 0-30 cm
# apart from 30-100). For the agronomist to confirm.
SURFACE_BOTTOM_CM = 30.0


def _finite(value: Any) -> float | None:
    try:
        number = None if isinstance(value, (bool, str)) or value is None else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number is not None and math.isfinite(number) and number >= 0 else None


def _interval(reading: dict) -> tuple[float, float] | None:
    top, bottom = _finite(reading.get("depth_from_cm")), _finite(reading.get("depth_to_cm"))
    return (top, bottom) if top is not None and bottom is not None and top < bottom else None


def is_surface_reading(reading: dict) -> bool:
    """A sample of the surface layer alone; one of unknown depth is not."""
    depth = _interval(reading)
    return depth is not None and depth[0] == 0 and depth[1] <= SURFACE_BOTTOM_CM


def _is_answered(critical: dict, later: list[dict]) -> bool:
    """Whether later readings of the same place measured the whole depth of a critical one.

    A sample mixed over a thicker layer answers for a part of it only if that part could not
    hide a critical value in its mean. A depth nobody recorded may be the surface or the layer
    under it: it is answered once each of the two was measured."""
    depth = _interval(critical)
    if depth is None:
        layers = ((0.0, SURFACE_BOTTOM_CM), (SURFACE_BOTTOM_CM, 2 * SURFACE_BOTTOM_CM))
        return all(
            _is_answered(critical | {"depth_from_cm": top, "depth_to_cm": bottom}, later)
            for top, bottom in layers
        )
    parts = []
    for reading in later:
        measured = _interval(reading)
        if measured is None:
            continue
        top, bottom = max(depth[0], measured[0]), min(depth[1], measured[1])
        if top >= bottom:
            continue
        mixed = (measured[1] - measured[0]) / (bottom - top)
        if mixed <= 1 or reading["value"] * mixed < SALINITY_CRITICAL_ECE:
            parts.append((top, bottom))
    reached = depth[0]
    for top, bottom in sorted(parts):
        if top > reached:
            break
        reached = max(reached, bottom)
    return reached >= depth[1]


def is_current_salinity_date(day: date | None, today: date) -> bool:
    """A dated analysis is current from the sampling day until the 365-day cutoff."""
    return day is not None and 0 <= (today - day).days < MAX_AGE_DAYS


def salinity_by_depth(readings: list[dict], today: date) -> dict[str, Any]:
    """The field's soil salinity from every EC reading it has: one rule for the stored state,
    field intelligence, the ETc page, the advice and the alerts (owner, 2026-12-26).

    A reading: ``value`` (dS/m), ``ece`` (saturated paste), ``accepted``, ``sampled_on`` (a day),
    ``depth_from_cm``/``depth_to_cm`` and ``zone_id`` (None: not known, of the whole field); other
    keys are passed through. A future day and a value that is no measurement are left out.
    ``doubted``: its laboratory accepted it and is unsure of it (``accepted`` is False).

    - ``surface``: the newest accepted ECe of the surface layer, within its age. A deeper layer,
      or a sample of unknown depth, never stands in for it.
    - ``status`` says why it is missing (``old``, ``other_extract``, ``unverified``,
      ``unknown_depth``, ``missing``), or ``complete``, or ``conflicting`` when two samples of one
      place and day disagree on a critical value (the higher one is taken), or ``unverified``
      beside a surface when a higher reading of it still waits for its review.
    - ``last_surface``: the newest accepted ECe of the surface when it is not the current one.
    - ``critical``: the highest accepted critical ECe of ANY depth and place that no later one of
      its own depth and place answers; ``current`` is False once it is past its age: a warning
      that asks for a new measurement, never today's salinity. A doubted one asks for a person
      too, after the sure ones, and answers for none.
    - ``layers``: the newest accepted ECe of each depth and place, shallowest first.

    Nothing here opens a valve or sets a leaching depth."""
    known = [
        r | {"value": value}
        for r in readings
        if (value := _finite(r.get("value"))) is not None
        and (r.get("sampled_on") is None or r["sampled_on"] <= today)
    ]
    dated = [r for r in known if r.get("sampled_on") is not None]

    def in_time(reading: dict) -> bool:
        return is_current_salinity_date(reading["sampled_on"], today)

    accepted = [r for r in dated if r.get("accepted")]
    eces = [r for r in accepted if r.get("ece")]
    at_surface = [r for r in accepted if is_surface_reading(r)]

    surface = last = None
    if at_surface:
        day = max(r["sampled_on"] for r in at_surface)
        newest = [r for r in at_surface if r["sampled_on"] == day]
        found = max((r for r in newest if r.get("ece")), key=lambda r: r["value"], default=None)
        if found is None:
            status = "other_extract"
        elif not in_time(found):
            status = "old"
        else:
            surface = found
            here = [
                r["value"]
                for r in newest
                if r.get("ece") and r.get("zone_id") == found.get("zone_id")
            ]
            if min(here) < SALINITY_CRITICAL_ECE <= found["value"]:
                status = "conflicting"
            elif any(
                r["value"] > found["value"] and r["sampled_on"] >= day
                for r in dated
                if not r.get("accepted") and r.get("ece") and is_surface_reading(r)
            ):
                status = "unverified"  # the accepted one governs; a higher one waits for review
            else:
                status = "complete"
        if surface is None:
            last = max(
                (r for r in at_surface if r.get("ece")),
                key=lambda r: (r["sampled_on"], r["value"]),
                default=None,
            )
    elif any(is_surface_reading(r) for r in known):
        status = "unverified"
    elif any(_interval(r) is None and in_time(r) for r in eces):
        status = "unknown_depth"
    else:
        status = "missing"

    def answered(reading: dict) -> bool:
        later = [
            r
            for r in eces
            if r["sampled_on"] > reading["sampled_on"]
            and r.get("zone_id") == reading.get("zone_id")
        ]
        return _is_answered(reading, later)

    doubted = [r for r in dated if r.get("doubted") and r.get("ece")]
    critical = max(
        (r for r in eces + doubted if r["value"] >= SALINITY_CRITICAL_ECE and not answered(r)),
        key=lambda r: (in_time(r), not r.get("doubted"), r["value"], r["sampled_on"]),
        default=None,
    )
    layers: dict[tuple, dict] = {}
    for reading in sorted(eces, key=lambda r: (r["sampled_on"], r["value"])):
        layers[(_interval(reading), reading.get("zone_id"))] = reading
    return {
        "surface": surface,
        "status": status,
        "last_surface": last,
        "critical": critical and critical | {"current": in_time(critical)},
        "layers": sorted(
            (r | {"current": in_time(r)} for r in layers.values()),
            key=lambda r: (_interval(r) or (math.inf, math.inf), str(r.get("zone_id") or "")),
        ),
    }


def _is_number(value: object, low: float, high: float) -> bool:
    """A finite number within the limits; NaN is within none, nor is one too large to compute with."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value) and low <= value <= high
    except OverflowError:
        return False


def _instant(value: object) -> datetime | None:
    """A day or a timestamp in UTC; one without a zone is raster's own, already in UTC."""
    try:
        read = datetime.fromisoformat(value)
        return read.astimezone(UTC) if read.tzinfo else read.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _is_ds_per_m(unit) -> bool:
    return unit is None or str(unit).replace(" ", "").lower() in {"ds/m", "dsm-1", "ds·m-1"}


def _lab_ec_readings(layers: list, now: datetime) -> list[dict]:
    """Every laboratory EC a profile carries, as ``core.salinity_policy`` reads them.

    ``ec`` is ECe; ``ec_1_5``, ``ec_unspecified`` … are of another extract, or of one nobody
    named, and are not compared with ECe thresholds. A sensor's bulk EC (9 dS/m read as
    "critical" salinity) or a field meter is not ECe either."""
    found: list[tuple[str, dict]] = []
    for layer in layers:
        props = layer.get("properties") if isinstance(layer, dict) else None
        for name, ec in props.items() if isinstance(props, dict) else ():
            if (name != "ec" and not str(name).startswith("ec_")) or not isinstance(ec, dict):
                continue
            chosen = ec | {
                "source_type": ec.get("selected_source"),
                "accepted": ec.get("verification_required") is False,
            }
            others = ec.get("alternatives")
            # A profile that tells the day and place of each reading tells them of the selected
            # one too; one composed before that has the selected value alone.
            told = [
                x
                for x in (others if isinstance(others, list) else [])
                if isinstance(x, dict) and "observed_at" in x
            ]
            for x in told or [chosen]:
                sampled = _instant(x.get("observed_at"))
                if (
                    x.get("source_type") != "laboratory"
                    or not _is_number(x.get("value"), 0, math.inf)
                    or not _is_ds_per_m(x.get("unit"))
                    or (sampled is not None and sampled > now)
                ):
                    continue
                accepted = x.get("accepted") is True
                sure = _is_number(x.get("confidence"), MIN_CONFIDENCE, 1)
                reading = {
                    "value": x["value"],
                    "ece": name == "ec",
                    # A reading its own laboratory record is unsure of is not used; a critical
                    # one still asks for a person.
                    "accepted": accepted and sure,
                    "doubted": accepted and not sure,
                    "sampled_on": sampled.date() if sampled else None,
                    "sampled_at": x.get("observed_at"),
                    "depth_from_cm": layer.get("depth_from_cm"),
                    "depth_to_cm": layer.get("depth_to_cm"),
                    "zone_id": x.get("zone_id"),
                    "source": "laboratory",
                    "evidence_ref": x.get("source_id"),
                }
                found.append((str(x.get("analysed_at") or ""), reading))
    # The newest analysis of one sample is its value. One laboratory report may hold several
    # samples under its one ``source_id``: each depth, place and day is a sample of its own.
    readings, seen = [], set()
    for _, reading in sorted(found, key=lambda x: x[0], reverse=True):
        of = ("evidence_ref", "ece", "accepted", "doubted", "depth_from_cm", "depth_to_cm")
        sample = (*(reading[k] for k in of), reading["zone_id"], reading["sampled_on"])
        if reading["evidence_ref"] is None or sample not in seen:
            seen.add(sample)
            readings.append(reading)
    return readings
