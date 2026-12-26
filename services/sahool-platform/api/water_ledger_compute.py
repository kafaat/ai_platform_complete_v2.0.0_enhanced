"""api/water_ledger_compute.py — منطق نقيّ لدفتر المياه اليوميّ (Daily Water Ledger).

وحدة نقيّة (بلا I/O، بلا قاعدة) تُختبَر بـunit: تحويل صفّ↔dict + تحقّق مدخلات.
قلّدت ``_row_to_prescription`` (routers/prescriptions.py) في فلسفتها.

صدق منهجيّ صارم (نمط ``decision_record``): الدفتر **تخزين/تدقيق** لقيم تُمرَّر من
المستدعي (أو محسوبة بمحرّكات FAO-56 القائمة ``core/engines/``) — **لا تخترع أرقاماً**.
الحقول الناقصة تبقى ``None`` (⇒ ``NULL`` في القاعدة) لا تُلفَّق ولا تُصفَّر. لا نُعيد
بناء نواة الريّ هنا.

Exception, named here so the label stays honest: ``project_farm_water_to_ledger`` (W1-13) runs
two statements on the caller's connection, inside the caller's transaction. It sits next to
``LEDGER_UPSERT_SQL`` because it writes the same table under the same report semantics.
"""

from __future__ import annotations

import datetime as _dt
import math
import os
from zoneinfo import ZoneInfo

from api.water_ledger_inputs import stored_rain_provenance

# الحقول الرقميّة الاختياريّة للدفتر (كلّها قد تكون None ⇒ NULL، لا تلفيق).
_NUMERIC_FIELDS = (
    "et0_mm",
    "kc",
    "etc_mm",
    "rain_mm",
    "irrigation_mm",
    "soil_moisture_pct",
    "depletion_mm",
    "deficit_mm",
    "confidence",
)

# الحقول النصّيّة الاختياريّة.
_TEXT_FIELDS = ("stage", "decision")

# أعمدة القراءة لجدول water_ledger (v98) — مطابقة لمخرَج الإدامة.
LEDGER_SELECT_COLS = (
    "field_id, ledger_date, et0_mm, kc, etc_mm, rain_mm, irrigation_mm, "
    "soil_moisture_pct, depletion_mm, deficit_mm, stage, decision, "
    "confidence, created_by, created_at, irrigation_reported_by, irrigation_source, "
    "rain_source, rain_provenance"
)

#: Columns a POST may write, in INSERT order. ``ledger_date`` is the key, not a column to write.
LEDGER_WRITABLE_COLUMNS = (*_NUMERIC_FIELDS[:-1], *_TEXT_FIELDS, "confidence")


def ledger_write_columns(fields_set) -> tuple[str, ...]:
    """The columns the caller actually sent (W0-13, finding mobile-3).

    The upsert used to replace every column of the day, so a body without ``et0_mm`` wrote
    NULL over the value the water-balance worker had computed. Only the columns present in
    the request are written on conflict now; an omitted column keeps its stored value, and
    an explicit ``null`` still clears it.
    """
    sent = set(fields_set)
    return tuple(c for c in LEDGER_WRITABLE_COLUMNS if c in sent)


# W0-13 (finding mobile-3): partial semantics. Each column is written on conflict only when the
# caller sent it ($17 lists the sent columns), so a body of {ledger_date, irrigation_mm} replayed
# from the mobile outbox no longer writes NULL over the ET0, depletion and confidence that the
# water-balance worker computed.
#
# Who owns the day stays in created_by alone, which is all the worker reads to decide whether to
# compute it (manual_entry_takes_precedence) and all its upsert guards on. irrigation_reported_by
# (v280) only says that a person reported the applied water on a day the worker owns, so the
# worker keeps that figure and recomputes the balance around it.
#
# Parameters: $15 created_by and $16 irrigation_reported_by for a new row (a report: the worker
# and the reporter; a note: the worker and NULL; any other write: the author and NULL), $17 the
# sent columns, $18 the worker's created_by, $19 the author. On conflict:
#   * a report ($16 set) on a worker day records the reporter; on any other day (a manual entry,
#     an as-applied reconciliation) it writes the figure and leaves the owner alone;
#   * any other write that states the water or the balance of a day a report opened and the worker
#     has not computed yet (worker row, no decision: the worker always writes one) takes the day
#     for its author, as it would have taken a new day;
#   * any other write that states the depletion takes a day the worker computed (_PERSONS_BALANCE)
#     and has no reporter: its irrigation is in the balance it states;
#   * any other write that sends irrigation_mm onto a worker day records its author as reporter
#     when it carries a figure, and clears the reporter when it clears the figure, so the stored
#     irrigation_mm is always the one the worker's balance uses.
_WORKER_DAY = "water_ledger.created_by = $18"
#
# A worker row with no decision is a day the worker has not computed (it always writes one). Such
# a row is opened by a report (W0-13) or the farm-ledger projection (W1-13), and the projection
# may later clear its figure and reporter (a record of unknown volume arrived), so "uncomputed"
# does not rest on a reporter being present. A remark a person left in ``decision`` is not the
# worker's either: such a day has no balance (water_ledger_auto.never_computed says the same).
_UNCOMPUTED_REPORT_DAY = (
    f"({_WORKER_DAY} AND (water_ledger.decision IS NULL OR water_ledger.depletion_mm IS NULL"
    " AND water_ledger.decision NOT LIKE 'auto:%'))"
)
#
# An entry takes such a day for its author when it states the day's water or its balance. A note
# that states neither (a stage, a reading, rain) leaves the day with the worker, as it does on a
# computed day: taken over, the day no longer received the farm records and verified runs that came
# after the note, and a figure a meter gave read as the person's own total.
_STATES_WATER_OR_BALANCE = (
    "('irrigation_mm' = ANY($17::text[]) AND EXCLUDED.irrigation_mm IS NOT NULL"
    " OR 'depletion_mm' = ANY($17::text[]) AND EXCLUDED.depletion_mm IS NOT NULL)"
)
_TAKES_UNCOMPUTED_DAY = f"({_UNCOMPUTED_REPORT_DAY} AND {_STATES_WATER_OR_BALANCE})"
#
# A person's depletion on a day the worker computed takes the day for its author. Left with the
# worker, its next pass (hourly) wrote its own figure over it, and nothing in the row told the
# correction from the worker's own balance. What the worker had derived from the replaced balance
# goes with it (its flags, deficit and confidence, as taw_mm and raw_mm already did), and so does a
# figure those flags said was assumed: without the flag an unobserved 0 mm would read as the
# person's. Everything else keeps its stored value (W0-13).
_STATES_BALANCE = (
    "($16::text IS NULL AND 'depletion_mm' = ANY($17::text[])"
    " AND EXCLUDED.depletion_mm IS NOT NULL)"
)
_PERSONS_BALANCE = f"({_STATES_BALANCE} AND {_WORKER_DAY})"
#
# created_at is when that balance was stated: water that ended before it is in the figure. The
# same figure sent again (an outbox does that) is not a new statement, so it does not move the
# time. With a note in ``decision`` other than the stored one it is: that is how a person confirms
# a figure that did not change, and an outbox repeats the note too. Put the time in the note: one
# that was sent before may come from an outbox. An empty note does not erase the stored one while
# the figure stays: without it, the first entry sent again would look like a new one. On a day
# without a person's balance created_at is, in the same way, when a person stated the day's total.
#
# Water reported onto the day afterwards is not in it, and has no time: the figure stays, and
# irrigation_reported_by names who reported it. On a person's day that column says only this, and
# the applied-water status holds the field while it is set (water_ledger_auto.ledger_anchor). A
# total no higher than the stored one is the same water sent again.
_NEW_BALANCE = (
    f"({_STATES_BALANCE} AND ({_WORKER_DAY}"
    " OR EXCLUDED.depletion_mm IS DISTINCT FROM water_ledger.depletion_mm"
    " OR 'decision' = ANY($17::text[]) AND EXCLUDED.decision IS NOT NULL"
    " AND EXCLUDED.decision IS DISTINCT FROM water_ledger.decision))"
)
_KEEPS_NOTE = (
    f"(NOT {_WORKER_DAY} AND water_ledger.depletion_mm IS NOT NULL AND EXCLUDED.decision IS NULL"
    " AND NOT ('depletion_mm' = ANY($17::text[])"
    " AND EXCLUDED.depletion_mm IS DISTINCT FROM water_ledger.depletion_mm))"
)
_NEW_TOTAL = (
    f"(({_WORKER_DAY} OR water_ledger.depletion_mm IS NULL)"
    " AND 'irrigation_mm' = ANY($17::text[]) AND EXCLUDED.irrigation_mm IS NOT NULL"
    " AND (EXCLUDED.irrigation_mm IS DISTINCT FROM water_ledger.irrigation_mm"
    f" OR {_WORKER_DAY} AND (water_ledger.irrigation_reported_by IS NULL"
    " OR water_ledger.irrigation_reported_by LIKE 'as_applied:%'"
    " OR water_ledger.irrigation_reported_by LIKE 'manual_as_applied:%'"
    " OR water_ledger.irrigation_source IS NOT NULL)))"
)
_AFTER_PERSONS_BALANCE = (
    f"(NOT {_WORKER_DAY} AND water_ledger.depletion_mm IS NOT NULL"
    " AND 'irrigation_mm' = ANY($17::text[])"
    " AND EXCLUDED.irrigation_mm > COALESCE(water_ledger.irrigation_mm, 0))"
)


def _assumed(*notes: str) -> str:
    declared = "';' || substr(water_ledger.decision, 6) || ';'"
    return "(" + " OR ".join(f"{declared} LIKE '%;{note};%'" for note in notes) + ")"


LEDGER_UPSERT_SQL = (
    "INSERT INTO water_ledger "
    "(tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm, rain_mm, "
    " irrigation_mm, soil_moisture_pct, depletion_mm, deficit_mm, "
    " stage, decision, confidence, created_by, irrigation_reported_by, created_at, updated_at, "
    " rain_provenance) "
    "VALUES ($1::uuid, $2, $3, $4, $5, $6, $7::float8, $8, $9, $10, $11, $12, "
    " $13, $14, $15, $16, now(), now(), "
    " CASE WHEN $7::float8 IS NOT NULL THEN jsonb_build_object('stated_at', now()) END) "
    "ON CONFLICT (field_id, ledger_date) DO UPDATE SET "
    " et0_mm = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN EXCLUDED.et0_mm ELSE water_ledger.et0_mm END,"
    " kc = CASE WHEN 'kc' = ANY($17::text[]) THEN EXCLUDED.kc ELSE water_ledger.kc END,"
    " etc_mm = CASE WHEN 'etc_mm' = ANY($17::text[]) THEN EXCLUDED.etc_mm ELSE water_ledger.etc_mm END,"
    " rain_mm = CASE WHEN 'rain_mm' = ANY($17::text[]) THEN EXCLUDED.rain_mm"
    f" WHEN {_PERSONS_BALANCE} AND {_assumed('precipitation_assumed_zero')}"
    " AND NOT COALESCE(water_ledger.rain_provenance ? 'stated_at', false) THEN NULL"
    " ELSE water_ledger.rain_mm END,"
    " irrigation_mm = CASE WHEN 'irrigation_mm' = ANY($17::text[]) THEN EXCLUDED.irrigation_mm"
    f" WHEN {_PERSONS_BALANCE} AND water_ledger.irrigation_reported_by IS NULL"
    f" AND {_assumed('irrigation_unobserved', 'irrigation_volume_untracked')} THEN NULL"
    " ELSE water_ledger.irrigation_mm END,"
    " soil_moisture_pct = CASE WHEN 'soil_moisture_pct' = ANY($17::text[]) THEN EXCLUDED.soil_moisture_pct ELSE water_ledger.soil_moisture_pct END,"
    " depletion_mm = CASE WHEN 'depletion_mm' = ANY($17::text[]) THEN EXCLUDED.depletion_mm ELSE water_ledger.depletion_mm END,"
    " deficit_mm = CASE WHEN 'deficit_mm' = ANY($17::text[]) THEN EXCLUDED.deficit_mm"
    f" WHEN {_PERSONS_BALANCE} THEN NULL ELSE water_ledger.deficit_mm END,"
    " stage = CASE WHEN 'stage' = ANY($17::text[]) THEN EXCLUDED.stage ELSE water_ledger.stage END,"
    f" decision = CASE WHEN {_KEEPS_NOTE} THEN water_ledger.decision"
    " WHEN 'decision' = ANY($17::text[]) THEN EXCLUDED.decision"
    f" WHEN {_PERSONS_BALANCE} THEN NULL ELSE water_ledger.decision END,"
    " confidence = CASE WHEN 'confidence' = ANY($17::text[]) THEN EXCLUDED.confidence"
    f" WHEN {_PERSONS_BALANCE} THEN NULL ELSE water_ledger.confidence END,"
    # v279 provenance (W0-10) describes the worker's own values: a manual write that replaces
    # ET0, rain or the balance clears the matching provenance; an irrigation-only report keeps it.
    " et0_method = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.et0_method END,"
    " et0_quality = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.et0_quality END,"
    " weather_snapshot_id = CASE WHEN 'et0_mm' = ANY($17::text[]) THEN NULL"
    " ELSE water_ledger.weather_snapshot_id END,"
    " rain_source = CASE WHEN 'rain_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.rain_source END,"
    # Of a person's rain, only when they stated it: a run may not go on over rain its decision did
    # not know. The same figure sent again keeps its time.
    " rain_provenance = CASE WHEN NOT 'rain_mm' = ANY($17::text[]) OR water_ledger.rain_source IS NULL"
    " AND EXCLUDED.rain_mm IS NOT DISTINCT FROM water_ledger.rain_mm"
    " THEN water_ledger.rain_provenance WHEN EXCLUDED.rain_mm IS NULL THEN NULL"
    " ELSE jsonb_build_object('stated_at', now()) END,"
    " taw_mm = CASE WHEN 'depletion_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.taw_mm END,"
    " raw_mm = CASE WHEN 'depletion_mm' = ANY($17::text[]) THEN NULL ELSE water_ledger.raw_mm END,"
    " created_by = CASE WHEN $16::text IS NULL AND "
    + _TAKES_UNCOMPUTED_DAY
    + f" THEN $19 WHEN {_PERSONS_BALANCE} THEN $19 ELSE water_ledger.created_by END,"
    f" created_at = CASE WHEN {_NEW_BALANCE} OR {_NEW_TOTAL} THEN now()"
    " ELSE water_ledger.created_at END,"
    " irrigation_reported_by = CASE"
    f" WHEN {_NEW_BALANCE} THEN NULL"
    f" WHEN {_AFTER_PERSONS_BALANCE} THEN $19"
    f" WHEN $16::text IS NOT NULL AND {_WORKER_DAY} THEN $16"
    " WHEN $16::text IS NOT NULL THEN water_ledger.irrigation_reported_by"
    f" WHEN {_TAKES_UNCOMPUTED_DAY} THEN NULL"
    f" WHEN 'irrigation_mm' = ANY($17::text[]) AND {_WORKER_DAY}"
    " THEN CASE WHEN EXCLUDED.irrigation_mm IS NULL THEN NULL ELSE $19 END"
    " ELSE water_ledger.irrigation_reported_by END,"
    # v284 (W1-13): a figure written here is the caller's, not the farm ledger's projection.
    " irrigation_source = CASE WHEN 'irrigation_mm' = ANY($17::text[]) THEN NULL"
    " ELSE water_ledger.irrigation_source END,"
    " updated_at = now()"
)


def is_irrigation_report(columns) -> bool:
    """A person reporting the water they applied, and nothing else.

    Such a write never takes the day away from the worker: on a new day it opens a row owned by
    the worker (``created_by``) with the reporter in ``irrigation_reported_by``, and on a worker
    row it changes the applied water only.
    """
    return tuple(columns) == ("irrigation_mm",)


def takes_new_day(entry: dict, columns) -> bool:
    """Whether an entry that opens a day takes it for its author.

    The rule of ``_TAKES_UNCOMPUTED_DAY`` for a day that has no row yet: the entry states the
    day's water or its balance. A note alone (a stage, a reading, rain) leaves the day with the
    worker, else the farm records that come after the note are not written into it.
    """
    return not is_irrigation_report(columns) and (
        entry["irrigation_mm"] is not None or entry["depletion_mm"] is not None
    )


def parse_ledger_date(value) -> _dt.date:
    """يحوّل تاريخ الدفتر إلى ``datetime.date`` (يقبل date أو نصّ ISO ``YYYY-MM-DD``).

    نقيّ (لا I/O). يرفع ``ValueError`` على مدخل غير صالح (يلتقطه الراوتر ⇒ 422).
    لا اختراع تاريخ افتراضيّ — التاريخ مفتاح القيد الفريد (idempotency).
    """
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, str):
        # ``date.fromisoformat`` يرفض الصيغ غير ``YYYY-MM-DD`` ⇒ ValueError.
        return _dt.date.fromisoformat(value.strip())
    raise ValueError("ledger_date يجب أن يكون تاريخاً أو نصّاً ISO (YYYY-MM-DD)")


def _coerce_number(value):
    """يحوّل قيمة رقميّة اختياريّة إلى float أو None (لا تلفيق).

    None/نصّ فارغ ⇒ None (⇒ NULL). قيمة غير قابلة للتحويل ⇒ ``ValueError``
    (يلتقطها الراوتر ⇒ 422) — لا نُصفّر ولا نخترع رقماً.
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool نوع فرعيّ من int — نرفضه صراحةً (لا معنى عدديّ)
        raise ValueError("قيمة عدديّة غير صالحة (bool)")
    if isinstance(value, str):
        s = value.strip()
        if s == "":
            return None
        value = s
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"قيمة عدديّة غير صالحة: {value!r}") from e
    if not math.isfinite(number):  # NaN passes the table's range checks and stops the day's balance
        raise ValueError(f"قيمة عدديّة غير صالحة: {value!r}")
    return number


def normalize_ledger_input(payload: dict) -> dict:
    """يتحقّق ويُطبِّع مدخل قيد الدفتر اليوميّ (نقيّ، بلا I/O).

    يُرجِع dict جاهزاً للإدامة بمفاتيح أعمدة ``water_ledger``. الحقول الرقميّة
    الناقصة/الفارغة ⇒ None (⇒ NULL، لا تلفيق)؛ الحقول النصّيّة الناقصة ⇒ None.
    ``ledger_date`` إلزاميّ (مفتاح idempotency) ⇒ ``ValueError`` إن غاب أو فسد.
    يرفع ``ValueError`` على أيّ مدخل غير صالح (يلتقطه الراوتر ⇒ 422).
    """
    if "ledger_date" not in payload or payload.get("ledger_date") in (None, ""):
        raise ValueError("ledger_date إلزاميّ (مفتاح القيد اليوميّ)")
    out: dict = {"ledger_date": parse_ledger_date(payload["ledger_date"])}
    for key in _NUMERIC_FIELDS:
        out[key] = _coerce_number(payload.get(key))
    for key in _TEXT_FIELDS:
        val = payload.get(key)
        if val is None:
            out[key] = None
        elif isinstance(val, str):
            stripped = val.strip()
            if key == "decision" and stripped.startswith("auto:"):
                raise ValueError("auto: is reserved for the water-balance worker")
            out[key] = stripped or None
        else:
            raise ValueError(f"الحقل {key} يجب أن يكون نصّاً أو None")
    return out


def row_to_ledger_entry(row) -> dict:
    """يحوّل صفّ ``water_ledger`` إلى dict (نقيّ، لا I/O) — يُختبَر بـunit بلا قاعدة.

    قلّد ``_row_to_prescription``: ``ledger_date`` (date) و``created_at`` (timestamptz)
    يُنسَّقان ISO؛ نصّاً أصلاً (mock) يُمرَّران كما هما. القيم الرقميّة الناقصة تبقى
    None (⇒ لا تلفيق). لا اختراع حقول غير موجودة في الصفّ.
    """
    ledger_date = row["ledger_date"]
    date_iso = ledger_date.isoformat() if hasattr(ledger_date, "isoformat") else (ledger_date or "")
    created = row["created_at"]
    created_iso = created.isoformat() if hasattr(created, "isoformat") else (created or "")
    return {
        "field_id": row["field_id"],
        "ledger_date": date_iso,
        "et0_mm": row["et0_mm"],
        "kc": row["kc"],
        "etc_mm": row["etc_mm"],
        "rain_mm": row["rain_mm"],
        "rain_source": _optional(row, "rain_source"),
        "rain_provenance": stored_rain_provenance(row),
        "irrigation_mm": row["irrigation_mm"],
        "soil_moisture_pct": row["soil_moisture_pct"],
        "depletion_mm": row["depletion_mm"],
        "deficit_mm": row["deficit_mm"],
        "stage": row["stage"],
        "decision": row["decision"],
        "confidence": row["confidence"],
        "created_by": row["created_by"],
        "created_at": created_iso,
        # v280: who reported irrigation_mm on a worker-computed day (None for the worker's own
        # figure or a full manual entry); on a person's own day, who reported water after they
        # stated the balance, which lacks it. A row read before v280, or a stub, has no such key.
        "irrigation_reported_by": _optional(row, "irrigation_reported_by"),
        # v284 (W1-13): 'farm_ledger' when irrigation_mm is the projection of the day's measured
        # farm_water_records; None for the row writer's own figure.
        "irrigation_source": _optional(row, "irrigation_source"),
    }


def _optional(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


# ─── W1-13 (finding water-5, manual part): measured farm water → the daily ledger ──────────────
#
# Water a farmer measured in the farm operations ledger (``farm_water_records.water_volume_m3``
# on a completed operation for a field) never reached ``water_ledger``, so the balance read the
# day as "no irrigation recorded" and recommended watering a watered field. The day's measured
# volume is now projected onto ``irrigation_mm`` as a declared source.

#: ``water_ledger.irrigation_source`` for a figure projected from the farm ledger (v284).
IRRIGATION_SOURCE_FARM_LEDGER = "farm_ledger"


def irrigation_mm_from_volume(volume_m3, area_ha) -> float | None:
    """Applied depth in mm of ``volume_m3`` spread over ``area_ha``: m3 / ha / 10.

    1 mm over 1 ha is 10 m3, so 500 m3 on 1 ha is 50 mm. An unknown or non-positive area gives
    ``None``: no depth is invented from a field whose size is not recorded.
    """
    if volume_m3 is None or area_ha is None:
        return None
    try:
        volume = _coerce_number(volume_m3)
        area = _coerce_number(area_ha)
    except (ValueError, OverflowError):
        return None
    if volume is None or area is None:
        return None
    if not (math.isfinite(volume) and math.isfinite(area)) or area <= 0 or volume < 0:
        return None
    depth = volume / area / 10.0
    return depth if math.isfinite(depth) else None


#: Serializes the projections of one (tenant, field, day). The projection reads the day's sum
#: and then overwrites ``irrigation_mm`` with it; without a lock taken *before* the sum, two
#: overlapping operation POSTs for the same field and day each sum only their own uncommitted
#: record (READ COMMITTED) and the later upsert replaces the earlier figure with its partial
#: sum, losing water. The lock is held to the end of the caller's transaction, and the sum runs
#: as a later statement, so under READ COMMITTED it sees every record committed by a projection
#: that held the lock before it.
FARM_WATER_DAY_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"


def farm_water_day_lock_key(tenant_id: str, field_id: str, day) -> str:
    return f"water-ledger:farm-projection:{tenant_id}:{field_id}:{day.isoformat()}"


#: The ledger's local day comes from ``WATER_LEDGER_TIMEZONE`` (the water-balance worker's own
#: setting), not the database's ``CURRENT_DATE`` (UTC): a completed operation recorded in the
#: first local hours after midnight is today's work in the ledger, not future work.
def ledger_timezone() -> str:
    return os.getenv("WATER_LEDGER_TIMEZONE", "Asia/Aden")


#: The day's farm water on one field, actual work only (the farm ledger's definition of an
#: actual operation: completed and not dated after today, today being the ledger's local day).
#: ``measured`` counts the records that carry a volume; a record with hours but no volume is
#: water applied in an unknown amount. ``local_today`` is the ledger's local day.
FARM_WATER_DAY_SQL = (
    "SELECT (SELECT f.area_ha FROM fields f WHERE f.field_id = $2 AND f.tenant_id = $1::uuid)"
    " AS area_ha,"
    " (now() AT TIME ZONE $4)::date AS local_today,"
    " COUNT(w.water_record_id) AS records,"
    " COUNT(w.water_volume_m3) AS measured,"
    " SUM(w.water_volume_m3) AS volume_m3,"
    " COUNT(*) FILTER (WHERE w.measurement_method = 'meter_net_root_zone') AS net_records,"
    " COUNT(*) FILTER (WHERE w.measurement_method = 'meter_gross_field') AS gross_records"
    " FROM farm_water_records w"
    " JOIN farm_operation_ledger o"
    " ON o.operation_id = w.operation_id AND o.tenant_id = w.tenant_id"
    " WHERE w.tenant_id = $1::uuid AND w.field_id = $2 AND w.record_date = $3"
    " AND o.status = 'completed' AND o.operation_date <= (now() AT TIME ZONE $4)::date"
)

# The W0-13 report semantics, for the farm ledger: only irrigation_mm is written, the reporter
# goes in irrigation_reported_by so the water-balance worker keeps the figure and recomputes the
# balance around it, and the day stays the worker's. The WHERE leaves any other writer's day
# alone (a person's full entry, an as-applied reconciliation): their figure is the authority for
# that day and the projection reports that it did not write. A re-projection of the same day
# replaces the figure (the day's sum, not an increment), so a retried or repeated projection
# never counts the same water twice.
FARM_LEDGER_IRRIGATION_UPSERT_SQL = (
    "INSERT INTO water_ledger"
    " (tenant_id, field_id, ledger_date, irrigation_mm, created_by, irrigation_reported_by,"
    " irrigation_source, created_at, updated_at)"
    " VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, now(), now())"
    " ON CONFLICT (field_id, ledger_date) DO UPDATE SET"
    " irrigation_mm = EXCLUDED.irrigation_mm,"
    " irrigation_reported_by = EXCLUDED.irrigation_reported_by,"
    " irrigation_source = EXCLUDED.irrigation_source,"
    " updated_at = now()"
    " WHERE water_ledger.created_by = EXCLUDED.created_by"
    " AND (water_ledger.irrigation_reported_by IS NULL"
    " OR water_ledger.irrigation_source IS NOT DISTINCT FROM EXCLUDED.irrigation_source)"
    " RETURNING 1"
)

#: Why the upsert above wrote nothing: another writer owns the day, or a person reported the
#: day's applied water (W0-13, ``irrigation_reported_by`` without the farm-ledger source). A
#: person's report is their own measurement of the day; the projection neither replaces it nor
#: takes the reporter column away from them.
FARM_LEDGER_DAY_OWNER_SQL = (
    "SELECT created_by, irrigation_reported_by, irrigation_source FROM water_ledger"
    " WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date = $3"
)

#: A record of unknown volume makes the day's measured sum an understatement. A figure an earlier
#: projection wrote from the measured records alone would stay in the ledger as the day's
#: measured total, and the worker would keep it (it carries a reporter). It is withdrawn: the
#: figure, its reporter and its source are cleared, so the worker goes back to the
#: ``irrigation_runs`` evidence for that day (and says it is unobserved when there is none). Only
#: a farm-ledger figure on the worker's day is touched; a person's report or entry is left alone.
FARM_LEDGER_PROJECTION_WITHDRAW_SQL = (
    "UPDATE water_ledger SET irrigation_mm = NULL, irrigation_reported_by = NULL,"
    " irrigation_source = NULL, updated_at = now()"
    " WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date = $3"
    " AND created_by = $4 AND irrigation_source = $5"
    " RETURNING 1"
)


def ledger_today() -> _dt.date:
    return _dt.datetime.now(ZoneInfo(ledger_timezone())).date()


def last_entry_day() -> _dt.date:
    """The latest day an entry may be dated: tomorrow, for a balance measured after the evening's
    water. Whoever reads the field's newest day reads up to it. A row dated later is a mistyped
    date from before the route refused it, and says nothing of the field. Neither does tomorrow
    itself once its figures were cleared: read as the newest day, it would hide today's balance.
    Water a person stated for tomorrow counts, balance or none: nothing else would name it."""
    return ledger_today() + _dt.timedelta(days=1)


def ledger_day_start(day: _dt.date) -> _dt.datetime:
    """When a ledger day begins where the field is. Counted from midnight UTC, today's own row was
    dated in the future for the first hours of each day."""
    return _dt.datetime.combine(day, _dt.time.min, tzinfo=ZoneInfo(ledger_timezone()))


async def lock_field_ledger(conn, field_id: str) -> None:
    """Hold the field's ledger until the transaction ends. Taken before a write that goes on into
    other days: each starts from its own day, so two of them could wait for each other."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"water-ledger:days:{field_id}"
    )


async def day_before_entry(conn, *, field_id: str, entry: dict, columns):
    """The day as it is before the entry, locked until the entry is carried. ``None`` when it has
    no row, or when the entry is not one that :func:`carry_changed_day` carries."""
    await lock_field_ledger(conn, field_id)
    if entry["depletion_mm"] is not None or _CARRIED_COLUMNS.isdisjoint(columns):
        return None
    rows = await conn.fetch(
        "SELECT irrigation_mm, rain_mm, etc_mm FROM water_ledger"
        " WHERE field_id = $1 AND ledger_date = $2 FOR UPDATE",
        field_id,
        entry["ledger_date"],
    )
    return rows[0] if rows else None


#: What of a day, besides a stated depletion, changes the balances that rest on it.
_CARRIED_COLUMNS = frozenset({"irrigation_mm", "rain_mm", "etc_mm"})


async def carry_entry(conn, *, field_id: str, entry: dict, columns, before) -> dict:
    """What a person just wrote to a day (``before``: as it was), carried into the balances."""
    day = entry["ledger_date"]
    if entry["depletion_mm"] is not None:
        return await carry_persons_balance(conn, field_id=field_id, day=day)
    if _CARRIED_COLUMNS.isdisjoint(columns):
        return {}
    return await carry_changed_day(
        conn,
        field_id=field_id,
        day=day,
        total=entry["irrigation_mm"] is not None,
        drier=is_drier(before, entry, columns),
    )


def is_drier(before, entry: dict, columns) -> bool:
    """Does the entry take water from the day as it was stored (``before``), or add to its use?"""
    if before is None:
        return False
    if any(
        (before[c] or 0) > (entry[c] or 0) for c in ("irrigation_mm", "rain_mm") if c in columns
    ):
        return True
    used = before["etc_mm"]
    return (
        "etc_mm" in columns
        and used is not None
        and (entry["etc_mm"] is None or entry["etc_mm"] > used)
    )


async def carry_changed_day(conn, *, field_id: str, day, total: bool, drier: bool = False) -> dict:
    """Water a person reported for a day the worker computed, carried through today's balance.

    The worker computes today only, so a figure for an earlier day would stay in its row and reach
    no balance. The day and the worker's days after it are rebuilt as a verified booking's are; a
    day that cannot be is marked, and holds the field. ``drier``
    (:func:`is_drier`): the change leaves such a day's balance too low, so its mark is not the one
    of an upper bound, and no zero that rests on it is exact. ``total``: the person said how much water
    the day had, so its flags of unobserved or unmeasured irrigation go (as in the worker's pass).

    Today's row is left to the worker's next pass: until then it is not the figure its own inputs
    give, and the applied-water status says so. A day whose balance a person stated is not touched
    (LEDGER_UPSERT_SQL marks it).
    """
    from api.irrigation_closed_loop_runtime import (
        _PAST_CHAIN_SQL,
        STALE_CHAIN_NOTE,
        plan_verified_chain_recompute,
        store_rebuilt_chain,
    )
    from api.water_ledger_auto import (
        AUTO_CREATED_BY,
        DIRECTION_UNKNOWN_NOTE,
        ledger_notes_from_decision,
    )

    today, one = ledger_today(), _dt.timedelta(days=1)
    rows = [dict(r) for r in await conn.fetch(_PAST_CHAIN_SQL, field_id, day - one, today + one)]
    row = next((r for r in rows if r["ledger_date"] == day), None)
    if row is None or day > today:
        return {}
    if row["created_by"] != AUTO_CREATED_BY and row["depletion_mm"] is not None:
        return {}
    notes = ledger_notes_from_decision(row["decision"])
    if total and notes:
        unknown = {"irrigation_unobserved", "irrigation_volume_untracked"}
        kept = ";".join(n for n in notes if n not in unknown)
        row["decision"] = "auto:" + (kept or "daily_balance")
    updates, stale_from, uncomputed = plan_verified_chain_recompute(
        rows, day, water_ref="person_report"
    )
    if day == today:
        updates = []
    recomputed, stale_from = await store_rebuilt_chain(
        conn, field_id, updates, stale_from, DIRECTION_UNKNOWN_NOTE if drier else STALE_CHAIN_NOTE
    )
    out = {
        "balance_recomputed_by_worker": stale_from is None and (day == today or uncomputed),
        "ledger_recomputed_dates": recomputed,
    }
    return out if day == today else {**out, **_not_reached(stale_from)}


async def hold_until_next_pass(conn, *, field_id: str, day) -> None:
    """Mark today's balance when water was added to its row and nothing in the row shows it.

    A balance that rests on yesterday's is computed again by the applied-water status, which sees
    the difference. One that started from an estimate of skipped days cannot be: it is marked, and
    the worker's next pass writes the row anew.
    """
    if day == ledger_today():
        await carry_changed_day(conn, field_id=field_id, day=day, total=False)


_COMPLETED_RUNS_SQL = (
    "SELECT (started_at AT TIME ZONE $2)::date AS day, COALESCE(SUM(volume_mm), 0)::float8 AS mm,"
    " COUNT(*) FILTER (WHERE volume_mm IS NULL) AS untracked FROM irrigation_runs"
    " WHERE field_id = $1 AND status = 'completed'"
    " AND started_at >= ($3::date::timestamp AT TIME ZONE $2)"
    " AND started_at < ($4::date::timestamp AT TIME ZONE $2) GROUP BY 1"
)


async def completed_runs(conn, field_id: str, first, end) -> dict:
    """The completed valve runs of each day from ``first`` up to ``end``: depth, and how many
    have none."""
    runs = await conn.fetch(_COMPLETED_RUNS_SQL, field_id, ledger_timezone(), first, end)
    return {r["day"]: r for r in runs}


async def skipped_days_runs(conn, field_id: str, rows) -> dict:
    """:func:`completed_runs` of the days that a balance of ``rows`` (newest first) skipped."""
    balances = [r for r in rows if r["depletion_mm"] is not None]
    gaps = [
        (before["ledger_date"], row["ledger_date"])
        for row, before in zip(balances, balances[1:], strict=False)
        if (row["ledger_date"] - before["ledger_date"]).days > 1
    ]
    return await completed_runs(conn, field_id, gaps[-1][0], gaps[0][1]) if gaps else {}


_DAY_WATER_SQL = (
    "UPDATE water_ledger SET irrigation_mm = $3, updated_at = now()"
    " WHERE field_id = $1 AND ledger_date = $2 AND created_by = $4"
    " AND irrigation_reported_by IS NULL AND irrigation_source IS NULL"
)


async def catch_up_past_days(conn, *, field_id: str) -> list[str]:
    """The worker's past days made what their stored water gives; returns the days rebuilt.

    The worker computes today only. Water stored for a past day after that day's last pass (a
    valve run that ended late, a report from before reports were carried) is in no balance: the
    applied-water status holds the field for it, and nobody need ever touch that day again. So
    each pass first settles the days today's balance rests on (:func:`plan_catch_up`). Nothing is
    estimated: water without a stored depth stays unknown, and holds the field.
    """
    from api.irrigation_closed_loop_runtime import _PAST_CHAIN_SQL, store_rebuilt_chain
    from api.water_ledger_auto import (
        _LEDGER_ROWS_SQL,
        AUTO_CREATED_BY,
        LEDGER_CHAIN_WINDOW,
    )

    today = ledger_today()

    async def plan():
        yesterday = today - _dt.timedelta(days=1)
        rows = await conn.fetch(_LEDGER_ROWS_SQL, field_id, LEDGER_CHAIN_WINDOW, yesterday)
        rows = [dict(r) for r in reversed(rows)]
        if not rows:
            return [], []
        return plan_catch_up(
            rows, await completed_runs(conn, field_id, rows[0]["ledger_date"], today)
        )

    updates, unreached = await plan()
    if not updates and not unreached:
        return []
    # Again under lock: a person may have written to one of the days since.
    await lock_field_ledger(conn, field_id)
    first = min([u["ledger_date"] for u in updates] + [day for day, _note in unreached])
    await conn.fetch(_PAST_CHAIN_SQL, field_id, first, today)
    updates, unreached = await plan()
    for upd in updates:
        if "irrigation_mm" in upd:
            await conn.execute(
                _DAY_WATER_SQL, field_id, upd["ledger_date"], upd["irrigation_mm"], AUTO_CREATED_BY
            )
    recomputed, _stale = await store_rebuilt_chain(conn, field_id, updates, None)
    for day, note in unreached:
        await store_rebuilt_chain(conn, field_id, [], day, note)
    return recomputed


def plan_catch_up(rows, runs) -> tuple[list[dict], list[tuple]]:
    """What :func:`catch_up_past_days` writes, from the ledger's rows before today (ascending).

    ``runs``: the completed valve runs of each day (``mm``, ``untracked``). Returns the rebuilt
    rows, and the days that rested on a rebuilt one and cannot be rebuilt themselves, each with
    the note that says which way its balance may be wrong.

    * A worker's day whose water nobody reported gets the sum of its completed runs, and their
      flags: the worker's own rule for today.
    * A day whose balance is not the one its figures give on the day before is rebuilt.
    * A day after skipped ones is estimated again by the worker's rule, with the water stored for
      them (:func:`_after_skipped_days`).
    * A day says it inherited unknown water only while the day before it does have some.
    * A person's depletion, a measured start and a bootstrap are starts of their own.
    * A worker's balance outside what the soil can hold is rebuilt however little it is outside
      (advice is refused on it). One further out than rounding explains, which cannot be rebuilt,
      is marked and starts nothing.
    """
    from api.irrigation_closed_loop_runtime import STALE_CHAIN_NOTE
    from api.water_ledger_auto import (
        _SAME_DEPTH_MM,
        AUTO_CREATED_BY,
        DIRECTION_UNKNOWN_NOTE,
        applied_water_status,
        is_persons_total,
        ledger_notes_from_decision,
        stated_confidence,
    )
    from api.water_ledger_inputs import SAME_BALANCE_MM, _finite, _gone

    unknown = ("irrigation_unobserved", "irrigation_volume_untracked")

    def water_known(row) -> bool:
        notes = ledger_notes_from_decision(row["decision"]) or []
        return applied_water_status(notes) == "recorded" and DIRECTION_UNKNOWN_NOTE not in notes

    def outside_by(row) -> float:
        depth, taw = _finite(row["depletion_mm"]), _finite(row["taw_mm"])
        if depth is None or taw is None or taw <= 0:
            return 0.0  # the row does not say what its soil holds
        return max(-depth, depth - taw, 0.0)

    updates: list[dict] = []
    unreached: list[tuple] = []
    before, moved = None, 0.0  # the balance before, and by how much this plan changed it
    known = False  # is all the water of the balance before known?
    for stored in (r for r in rows if r["depletion_mm"] is not None):
        day, row, changes = stored["ledger_date"], dict(stored), {}
        notes = ledger_notes_from_decision(row["decision"])
        if row["created_by"] != AUTO_CREATED_BY or notes is None:
            before, moved, known = row, 0.0, notes is None and row["created_by"] != AUTO_CREATED_BY
            continue
        kept, run = [n for n in notes if n not in unknown], runs.get(day)
        if is_persons_total(row):
            run = None  # the person said how much water the whole day had
        elif row["irrigation_reported_by"] is None and row["irrigation_source"] is None and run:
            kept += ["irrigation_volume_untracked"] if run["untracked"] else []
            if abs(run["mm"] - float(row["irrigation_mm"] or 0.0)) > _SAME_DEPTH_MM:
                changes = {"irrigation_mm": run["mm"]}
        else:
            kept = list(notes)
        if STALE_CHAIN_NOTE in kept and known and not _gone(row):
            kept.remove(STALE_CHAIN_NOTE)
        row.update(changes, decision="auto:" + (";".join(kept) or "daily_balance"))
        again = computed_again(row, before, rows, runs)
        outside = outside_by(stored)
        if again is None:
            if outside > SAME_BALANCE_MM:
                if DIRECTION_UNKNOWN_NOTE not in notes:
                    unreached.append((day, DIRECTION_UNKNOWN_NOTE))
                before, moved, known = None, 0.0, False
                continue
            if moved:
                unreached.append((day, DIRECTION_UNKNOWN_NOTE if moved > 0 else STALE_CHAIN_NOTE))
            before, moved, known = stored, 0.0, water_known(stored)
            continue
        says = set(ledger_notes_from_decision(again["decision"]))
        flagged = (says ^ set(notes)) & {*unknown, STALE_CHAIN_NOTE, *_ESTIMATED_WATER}
        # A capped day stored before the cap lowered the confidence says more than it knows.
        flagged = flagged or (
            "depletion_capped_at_taw" in says
            and (stated_confidence(stored.get("confidence")) or 0.0) > again["confidence"]
        )
        by = again["depletion_mm"] - float(stored["depletion_mm"])
        if outside and (stated := stated_confidence(stored.get("confidence"))) is not None:
            again["confidence"] = min(stated, again["confidence"])  # arithmetic proves nothing new
        if abs(by) <= SAME_BALANCE_MM and not changes and not flagged and not outside:
            before, moved, known = stored, 0.0, water_known(stored)
            continue
        updates.append(
            {
                **changes,
                **{k: again[k] for k in ("depletion_mm", "deficit_mm", "confidence", "decision")},
                "ledger_date": day,
                "expected_depletion_mm": stored["depletion_mm"],
            }
        )
        before, moved = {**row, **again}, by if abs(by) > SAME_BALANCE_MM else 0.0
        known = water_known(before)
    return updates, unreached


_ESTIMATED = "missing_days_consumption_estimated"
_ESTIMATED_WATER = (
    "missing_days_irrigation_unobserved",
    "missing_days_irrigation_volume_untracked",
)


def follows_skipped_days(row, before) -> bool:
    """Does the worker's ``row`` start from an estimate of days that have no balance?"""
    from api.water_ledger_auto import ledger_notes_from_decision, starts_itself

    if _ESTIMATED in (ledger_notes_from_decision(row["decision"]) or []):
        return True
    gap = before is not None and (row["ledger_date"] - before["ledger_date"]).days > 1
    return gap and not starts_itself(row)


def computed_again(row, before, rows, runs) -> dict | None:
    """The worker's ``row`` as its own figures give it on the balance ``before`` it.

    Asked of the figures, not of ``updated_at``: any write to a row moves that (a report of
    irrigation, say) while its balance still stands on what it was computed from. ``rows``: the
    ledger's days, those without a balance included; ``runs``: :func:`completed_runs`. Both are
    read for a day that follows skipped ones only. ``None``: it cannot be told.
    """
    from api.water_ledger_auto import AUTO_CREATED_BY
    from api.water_ledger_inputs import _rebuilt_on

    if follows_skipped_days(row, before):
        return _after_skipped_days(row, before, rows, runs)
    return _rebuilt_on(row, before, AUTO_CREATED_BY)


def _after_skipped_days(row, before, rows, runs) -> dict | None:
    """``row``, which follows skipped days, estimated again from the balance ``before`` them.

    As the worker does (``compute_daily_ledger_entry``): each skipped day used today's ETc and got
    the water stored for it, or stated there by a person who gave no balance, their rain included.
    ``None`` when the worker had computed one of the days and its balance is gone.
    """
    from api.water_ledger_auto import (
        AUTO_CREATED_BY,
        gap_irrigation_by_day,
        ledger_notes_from_decision,
        never_computed,
        stated_irrigation_by_day,
        stated_rain_by_day,
    )
    from api.water_ledger_inputs import _row_rebuildable, rebuild_ledger_row

    notes = ledger_notes_from_decision(row["decision"])
    if before is None or notes is None:
        return None
    notes = [n for n in notes if not n.startswith("missing_days_")]
    plain = {**row, "decision": "auto:" + (";".join(notes) or "daily_balance")}
    if not _row_rebuildable(plain, AUTO_CREATED_BY) or row["rain_mm"] < 0:
        return None
    first, day = before["ledger_date"], row["ledger_date"]
    between = [r for r in rows if first < r["ledger_date"] < day]
    if any(r["created_by"] == AUTO_CREATED_BY and not never_computed(r) for r in between):
        return None
    water, unobserved, untracked = gap_irrigation_by_day(
        [{"d": d, "mm": r["mm"], "untracked": r["untracked"], "runs": 1} for d, r in runs.items()],
        first,
        day,
        stated_irrigation_by_day(between),
        stated_rain_by_day(between),
    )
    start, taw = float(before["depletion_mm"]), float(row["taw_mm"])
    for mm in water:
        start = min(max(min(max(start, 0.0), taw) + float(row["etc_mm"]) - mm, 0.0), taw)
    gap = [_ESTIMATED]
    gap += [n for n, seen in zip(_ESTIMATED_WATER, (unobserved, untracked), strict=True) if seen]
    return rebuild_ledger_row(
        {**row, "decision": "auto:" + ";".join([*gap, *notes])},
        start_depletion_mm=start,
        rain_mm=float(row["rain_mm"]),
        rain_source=row["rain_source"],
        taw_mm=taw,
        raw_mm=float(row["raw_mm"]),
    )


def _not_reached(stale_from) -> dict:
    if stale_from is None:
        return {}
    return {
        "ledger_chain_stale_from": stale_from.isoformat(),
        "note_ar": (
            f"لم يبلغ القيدُ الأيّامَ من {stale_from.isoformat()} (يومٌ متخطّى أو قيدٌ بلا سعةٍ "
            "مخزَّنة): أدخِل استنزاف اليوم ليقوم الميزان عليه."
        ),
    }


async def carry_persons_balance(conn, *, field_id: str, day) -> dict:
    """A person's depletion for ``day`` carried through the worker's days after it, today included.

    In the transaction that stored it: the worker itself computes only its own today, from
    yesterday's stored balance, so a correction of an earlier day would never have reached it. A
    day that cannot be rebuilt (it followed a skipped day, or has no stored TAW) keeps its figure
    and is marked: neither it nor what follows rests on the correction. A day with a start of its
    own ends the carry, and the answer names it.
    """
    from api.irrigation_closed_loop_runtime import _PAST_CHAIN_SQL, store_rebuilt_chain
    from api.water_ledger_auto import DIRECTION_UNKNOWN_NOTE
    from api.water_ledger_inputs import CARRY_ENDED_BY_BOOTSTRAP, plan_correction_recompute

    tomorrow = ledger_today() + _dt.timedelta(days=1)
    rows = [dict(r) for r in await conn.fetch(_PAST_CHAIN_SQL, field_id, day, tomorrow)]
    if not rows or rows[0]["ledger_date"] != day:
        return {"ledger_recomputed_dates": []}
    updates, stale_from, ended = plan_correction_recompute(rows)
    recomputed, stale_from = await store_rebuilt_chain(
        conn, field_id, updates, stale_from, DIRECTION_UNKNOWN_NOTE
    )
    out = {"ledger_recomputed_dates": recomputed, **_not_reached(stale_from)}
    if ended is not None and stale_from is None:
        at, by = ended
        out.update(ledger_carry_ended_at=at.isoformat(), ledger_carry_ended_by=by)
        if by == CARRY_ENDED_BY_BOOTSTRAP:
            out["note_ar"] = (
                f"لم يُحمَل الاستنزاف إلى {at.isoformat()} وما بعده: سبقته أيّامٌ بلا قيدٍ فبدأ "
                "الميزان فيه من السعة الحقليّة افتراضاً. أدخِل استنزاف اليوم ليقوم الميزان عليه."
            )
    return out


async def _refresh_farm_chain(conn, *, field_id, booked_date, today):
    # Share the worker-compatible recompute and stale guard. Imported here because
    # the runtime also gets ledger_timezone from this module.
    from api.irrigation_closed_loop_runtime import _recompute_past_chain

    return await _recompute_past_chain(
        conn,
        field_id=field_id,
        booked_date=booked_date,
        today=today,
        water_at=None,  # a farm record has a day and no time: it ends the next day's anchor
        water_ref=IRRIGATION_SOURCE_FARM_LEDGER,
    )


async def project_farm_water_to_ledger(
    conn, *, tenant_id: str, field_id: str, record_date, reporter: str, auto_created_by: str
) -> dict:
    """Project the day's measured farm water on ``field_id`` onto ``water_ledger.irrigation_mm``.

    Runs on the caller's connection, inside its transaction (the farm operation and its ledger
    figure commit or roll back together). Withdraw only the farm projection when the day has no
    completed water record, when any record that day has no volume (the sum would understate the
    water and the worker would take it as the measured total; a figure an earlier projection
    wrote for that day is withdrawn), when the field has no area, when another writer owns the
    day, or when a person reported the day's applied water. Otherwise writes
    ``volume / area / 10`` mm with ``irrigation_source='farm_ledger'``.

    A day with no ledger row gets a row that carries the figure and no balance (the worker
    computes only its own today). The worker reads such an uncomputed row as a skipped day, not
    as the prior balance (``run_water_ledger_once``), so it never breaks the depletion chain.

    Projections of the same (tenant, field, day) are serialized by a transaction-scoped
    advisory lock taken before the day's sum, so concurrent operations never lose water.

    A past change revisits computed balances in the same transaction. The receipt
    distinguishes rebuilt dates, skipped days left to the worker, and stale chains.
    """
    day = parse_ledger_date(record_date)
    await conn.execute(FARM_WATER_DAY_LOCK_SQL, farm_water_day_lock_key(tenant_id, field_id, day))
    await lock_field_ledger(conn, field_id)
    row = await conn.fetchrow(FARM_WATER_DAY_SQL, tenant_id, field_id, day, ledger_timezone())
    base = {"ledger_date": day.isoformat(), "source": IRRIGATION_SOURCE_FARM_LEDGER}
    records = int(row["records"] or 0) if row else 0
    if row is None:
        raise RuntimeError("water aggregate did not return a row")

    async def with_balance_status(receipt):
        today = row["local_today"]
        if today is None or day >= today:
            await hold_until_next_pass(conn, field_id=field_id, day=day)
            return receipt
        chain = await _refresh_farm_chain(conn, field_id=field_id, booked_date=day, today=today)
        complete = (
            day.isoformat() in chain["ledger_recomputed_dates"]
            and chain["ledger_chain_stale_from"] is None
        )
        if not complete:
            receipt.setdefault("reason", "past_day_balance_not_recomputed")
        return {**receipt, **chain, "balance_recomputed": complete}

    async def withdraw(reason, **details):
        withdrawn = await conn.fetchval(
            FARM_LEDGER_PROJECTION_WITHDRAW_SQL,
            tenant_id,
            field_id,
            day,
            auto_created_by,
            IRRIGATION_SOURCE_FARM_LEDGER,
        )
        out = {**base, "status": "skipped", "reason": reason, **details}
        if withdrawn:
            return await with_balance_status({**out, "withdrawn_projection": True})
        return out

    if not records:
        return await withdraw("no_completed_water_record")
    net = int(row.get("net_records") or 0)
    gross = int(row.get("gross_records") or 0)
    # A gross meter has no recorded efficiency snapshot. Do not mix bases.
    basis_unknown = gross > 0 or 0 < net < records
    if int(row["measured"] or 0) < records or basis_unknown:
        reason = "unmeasured_water_record"
        if basis_unknown:
            reason = "missing_efficiency_snapshot" if gross == records else "mixed_water_basis"
        return await withdraw(reason)
    irrigation_mm = irrigation_mm_from_volume(row["volume_m3"], row["area_ha"])
    if irrigation_mm is None:
        if irrigation_mm_from_volume(row["volume_m3"], 1) is None:
            return await withdraw("invalid_water_volume")
        return await withdraw("field_area_unknown", volume_m3=float(row["volume_m3"]))
    volume = float(row["volume_m3"])
    area = float(row["area_ha"])
    stored = await conn.fetchval(
        FARM_LEDGER_IRRIGATION_UPSERT_SQL,
        tenant_id,
        field_id,
        day,
        irrigation_mm,
        auto_created_by,
        reporter,
        IRRIGATION_SOURCE_FARM_LEDGER,
    )
    # v100 does not encode the measurement point. The geometric depth does not
    # prove root-zone infiltration. Do not invent a gross/net conversion.
    out = {
        **base,
        "volume_m3": volume,
        "area_ha": area,
        "irrigation_mm": irrigation_mm,
        "depth_basis": "volume_over_field_area",
        "measurement_basis": "net_root_zone" if net == records else "legacy_unclassified",
        "needs_basis_review": net != records,
        "infiltrated_depth_mm": irrigation_mm if net == records else None,
    }
    if stored is None:
        owner = await conn.fetchrow(FARM_LEDGER_DAY_OWNER_SQL, tenant_id, field_id, day)
        reason = (
            "day_reported_by_person"
            if owner is not None and owner["created_by"] == auto_created_by
            else "day_owned_by_another_writer"
        )
        return {**out, "status": "skipped", "reason": reason}
    return await with_balance_status({**out, "status": "projected"})
