"""Automatic irrigation holds and settles aquifer water through the manual path's authority.

ADR-0058 (IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01, owner DECISION-01). The platform turns a
dispatch authorization into a machine command at one point, ``POST
/api/v1/dispatch-authorizations/{id}/execute``. With ``AUTOMATIC_IRRIGATION_RESERVATION_ENABLED``
on, a command that may open water on a well field is asked of decision-service only while a live
reservation of its planned volume is held.

With it off nothing is reserved and an execute is the owner call alone. Reservations made while it
was on are still settled, released and swept; a tenant that never made one costs a catalogue
lookup and one existence check, and an unreadable reservations table never stops its settlement.

Reservation rows are linked by ``execution_ref_type='execution_request'`` and
``execution_ref_id=<dispatch authorization id>``: decision-service allows one execution request
per authorization, and the request's own id does not exist until the reservation is committed.

  execute              → reserved (volume and window from the owner's plan, never the body)
  owner's definite no  → cancelled, once every attempt that relied on it was refused
  timeout / 5xx        → stays reserved; the same authorization reuses it, never a second one
  device-acked OPEN    → active
  measured as-applied  → released through ``settle_aquifer_reservation``: remainder back to the
                         share, overrun booked in full and flagged
  provisional volume   → stays active and visible; nothing booked
  proven never to run  → cancelled (simulated, refused by the device's signed answer, or refused
                         by the actuator before it sent anything)
  later better reading → refused by name once settled: v298 writes a settlement once
  anything not proven  → stays held (budgeted rows never expire) and is listed in the sweep's
                         account (``water_still_held``)
  no reservation made  → a run opened while the flag was off is counted from its own as-applied
                         record while the flag is on (``_UNRESERVED_USE_SQL``)

A CLOSE or stop never enters this module: it is recognised before any read and passed through.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from api.canonical_as_applied_irrigation import (
    LEDGER_ELIGIBLE_VOLUME_QUALITIES,
    METER_BRACKET_TOLERANCE_MINUTES,
    WATER_SOURCE_NOT_ON_RECORD,
)
from api.irrigation_authoritative_reservation import (
    RESERVATION_FLOW_PLACES,
    ExecutionReservationPort,
    execution_reservations,
    flow_over_window,
    reserve_field_volume,
    reserved_m3,
    settle_measured_use,
)
from api.water_ledger_auto import LEDGER_CHAIN_WINDOW, run_closed_sql
from shared import automatic_irrigation_run as automatic_run
from shared.runtime_worker_contracts import env_bool

logger = logging.getLogger("sahool.irrigation.automatic_reservation")

RESERVATION_FLAG = "AUTOMATIC_IRRIGATION_RESERVATION_ENABLED"
AUTOMATIC_RESERVATION_REF_TYPE = "execution_request"
AUTOMATIC_RESERVATION_MODEL_VERSION = "automatic-irrigation-reservation/1"

_ENGINE_DOWN_CODES = frozenset({502, 503, 504})
# A 4xx of the owner proves this attempt created nothing, except the ones that say "try later".
_INCONCLUSIVE_CLIENT_CODES = frozenset({408, 425, 429})
# The owner holds a request for this authorization: its reservation must stay.
_REQUEST_EXISTS_REASON = "execution_request_already_exists"
# decision-service refuses a request after the plan's window; allow for the two clocks.
_PLAN_CLOCK_SKEW = timedelta(seconds=60)
# A receipt this new may stand beside a second actuator that took the same request and is about to
# send it. That one hands an OPEN over within 45 s of its claim or not at all
# (``OPEN_CLAIM_MAX_AGE_SEC`` in actuator-service), and no claim is given after a receipt.
_RECEIPT_SETTLED_SECONDS = 60
# Terminal delivery states in which the device never opened. ``publish_failed`` alone is not one: an
# older actuator wrote it when the message may have reached the broker. With the reason
# ``not_handed_to_broker`` it is (``_NEVER_RAN_SQL``): nothing was sent, and it is never sent again.
_NEVER_RAN_DELIVERY_STATES = ("simulated", "device_rejected")

_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"
# v195 table, v298 settlement columns and trigger, v316 as-applied producer.
_SCHEMA_READY_SQL = """
SELECT to_regclass('irrigation_resource_reservations') IS NOT NULL
   AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_aquifer_reservation_settlement'
                 AND NOT tgisinternal)
   AND EXISTS (SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass('as_applied_irrigation_runs')
                  AND attname = 'application_profile' AND NOT attisdropped)
"""
_READABLE_SQL = """
SELECT bool_and(COALESCE(has_table_privilege(to_regclass(t), 'SELECT'), false))
  FROM unnest(ARRAY['irrigation_resource_reservations', 'irrigation_resource_reservation_events',
                    'hydraulic_capacity_evaluations']) AS t
"""
_ANY_RESERVATION_SQL = """
SELECT EXISTS (SELECT 1 FROM irrigation_resource_reservations
                WHERE tenant_id = current_setting('app.current_tenant')::uuid
                  AND execution_ref_type = 'execution_request')
"""
_ZONE_FIELDS_SQL = """
SELECT z.zone, COALESCE(
         (SELECT f.field_id::text FROM fields f WHERE f.field_id::text = z.zone),
         (SELECT min(m.field_id::text) FROM management_zones m
           WHERE m.tenant_id = $1::uuid AND m.zone_id::text = z.zone
          HAVING count(DISTINCT m.field_id) = 1)) AS field_id
  FROM unnest($2::text[]) AS z(zone)
"""
_FIELD_AREA_SQL = "SELECT area_ha FROM fields WHERE field_id = $1"
# Attempts are appended to the reservation's own append-only event log (event_type 'reserved',
# one causation id each): which executes relied on this reservation, and which were refused.
_RECORD_EVENT_SQL = """
INSERT INTO irrigation_resource_reservation_events
    (tenant_id, reservation_id, event_type, causation_id, correlation_id, payload)
VALUES ($1, $2, $3, $4, $5, $6::jsonb) ON CONFLICT DO NOTHING
"""
_UNRESOLVED_ATTEMPTS_SQL = """
SELECT count(*) FROM irrigation_resource_reservation_events e
 WHERE e.tenant_id = $1 AND e.reservation_id = $2 AND e.event_type = 'reserved'
   AND e.payload ->> 'attempt_state' = 'requested'
   AND NOT EXISTS (
       SELECT 1 FROM irrigation_resource_reservation_events d
        WHERE d.tenant_id = e.tenant_id AND d.reservation_id = e.reservation_id
          AND d.event_type = 'reserved' AND d.payload ->> 'attempt_state' = 'refused'
          AND d.payload ->> 'attempt_id' = e.payload ->> 'attempt_id')
"""
# Automatic reservations still 'reserved' whose plan's dispatched OPEN ended in a state that
# proves the device never opened, with no other OPEN of that plan in any other state. Never the hold
# of a sealed run: its next opening relies on it, whatever became of this one (``settle_ended_run``).
_NEVER_RAN_SQL = """
SELECT DISTINCT r.execution_ref_id
  FROM irrigation_resource_reservations r
  JOIN irrigation_resource_reservation_events e
    ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
   AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'requested'
 WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request' AND r.state = 'reserved'
   AND ($4::text IS NULL OR r.execution_ref_id = $4)
   AND EXISTS (
       SELECT 1 FROM device_commands_log l
        WHERE l.tenant_id = r.tenant_id AND l.triggered_by = 'decision_dispatch'
          AND l.payload ->> 'execution_plan_id' = e.payload ->> 'execution_plan_id'
          AND lower(btrim(l.command)) = ANY($2::text[])
          AND (l.delivery_state = ANY($3::text[])
               OR (l.delivery_state = 'publish_failed'
                   AND l.delivery_reason = 'not_handed_to_broker')))
   AND NOT EXISTS (
       SELECT 1 FROM device_commands_log l
        WHERE l.tenant_id = r.tenant_id
          AND l.payload ->> 'execution_plan_id' = e.payload ->> 'execution_plan_id'
          AND lower(btrim(l.command)) = ANY($2::text[])
          AND (l.payload ? 'run_opening'
               OR NOT COALESCE((l.delivery_state = ANY($3::text[])
               OR (l.delivery_state = 'publish_failed'
                   AND l.delivery_reason = 'not_handed_to_broker')), false)))
 ORDER BY r.execution_ref_id
"""
# Would this command water a field twice for one deficit? (ADR-0058 §9.) Two plans are never proven
# to answer different deficits, so what is asked is whether the decision could have known about the
# field's other automatic irrigation. Returns that irrigation's authorization and why it stops this
# one: ``held``, water held for an opening nobody has recorded; ``unbooked``, a run whose volume is
# in no balance and since which nobody has stated the field's balance; ``earlier``, a run booked, or
# a balance stated, after the decision was made. A run whose meter proved that nothing flowed is no
# dose. ``$6``: the plan of a sealed run that has started, whose own openings are the same dose.
# The third part: water a person stated. No balance booked it, or not all of it (a sealed run may
# have openings on record beside the one nobody could settle), so it too waits for the field's
# balance to be stated after it.
_OTHER_DOSE_SQL = """
SELECT 1 AS rank, r.execution_ref_id AS other, e.payload ->> 'execution_plan_id' AS plan_id,
       'held' AS why, e.occurred_at AS since, NULL::timestamptz AS ended, false AS closed
  FROM irrigation_resource_reservations r
  JOIN irrigation_resource_reservation_events e
    ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
   AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'requested'
 WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request' AND r.state = 'reserved'
   AND e.payload ->> 'field_id' = $2 AND e.payload ->> 'execution_plan_id' IS DISTINCT FROM $6
UNION ALL
SELECT 2, u.other, u.plan_id, CASE WHEN u.known_at IS NULL THEN 'unbooked' ELSE 'earlier' END,
       COALESCE(u.known_at, u.ended), u.ended, u.closed
  FROM (SELECT r.authorization_id AS other, r.execution_plan_id AS plan_id,
               x.ended, o.closed IS NOT NULL AS closed,
               CASE WHEN w.status = 'reconciled'
                    THEN GREATEST(r.created_at, w.created_at, w.reconciled_at, x.ended)
                    ELSE (SELECT min(l.created_at) FROM water_ledger l
                           WHERE l.field_id = r.field_id AND l.depletion_mm IS NOT NULL
                             AND l.created_by IS DISTINCT FROM $4
                             AND COALESCE(l.decision, '') <> ALL($5::text[])
                             AND l.ledger_date <= (now() AT TIME ZONE $7)::date + 1
                             AND l.created_at >= x.ended) END AS known_at
          FROM as_applied_irrigation_runs r
          JOIN LATERAL (
               SELECT min(c.observed_at) FILTER (WHERE c.state = 'running') AS opened,
                      max(c.observed_at) FILTER (WHERE c.state = 'completed') AS closed
                 FROM as_applied_irrigation_receipts c
                WHERE c.tenant_id = r.tenant_id AND c.run_id = r.id) o ON o.opened IS NOT NULL
          CROSS JOIN LATERAL (SELECT COALESCE(o.closed, r.planned_end_at) AS ended) x
          LEFT JOIN irrigation_water_ledger_reconciliations w
            ON w.tenant_id = r.tenant_id AND w.run_id = r.id
         WHERE r.tenant_id = $1 AND r.field_id = $2 AND r.application_profile = 'fixed_block_valve'
           AND r.execution_plan_id IS DISTINCT FROM $6
           AND NOT COALESCE(w.applied_volume_m3 = 0
                            AND w.payload ->> 'volume_quality' = 'measured_meter', false)) u
 WHERE u.known_at IS NULL OR u.known_at > $3
UNION ALL
SELECT 2, s.other, s.plan_id, CASE WHEN s.known_at IS NULL THEN 'unbooked' ELSE 'earlier' END,
       COALESCE(s.known_at, s.ended), s.ended, true
  FROM (SELECT r.execution_ref_id AS other, e.payload ->> 'execution_plan_id' AS plan_id,
               e.occurred_at AS ended,
               (SELECT min(l.created_at) FROM water_ledger l
                 WHERE l.field_id = $2 AND l.depletion_mm IS NOT NULL
                   AND l.created_by IS DISTINCT FROM $4
                   AND COALESCE(l.decision, '') <> ALL($5::text[])
                   AND l.created_at >= e.occurred_at
                   AND l.ledger_date BETWEEN (upper(r.active_interval) AT TIME ZONE $7)::date
                                         AND (now() AT TIME ZONE $7)::date + 1) AS known_at
          FROM irrigation_resource_reservations r
          JOIN irrigation_resource_reservation_events e
            ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
           AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'stated_by_person'
         WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request'
           AND e.payload ->> 'field_id' = $2
           AND ((e.payload ->> 'used_m3')::numeric > 0 OR e.payload ? 'against_record')
           AND e.payload ->> 'execution_plan_id' IS DISTINCT FROM $6) s
 WHERE s.known_at IS NULL OR s.known_at > $3
 ORDER BY 1, 4 DESC, 6 DESC, 2 LIMIT 1
"""
# What else a sealed run's dose no longer accounts for (ADR-0060): water a person gave the field,
# another command that may have opened its valve, or a balance or a day's water a person stated, all
# since the decision ($3). ``$4``: the run's own plan. Only a dispatched command is of it: one sent by
# hand may carry its id. A row's ``created_at`` is when a person stated its figure, but for water added
# to a day whose balance a person stated: only ``updated_at`` moves then. The farm ledger's water is read
# from its own records: a day may hold them and not show it.
_FIELD_WATER_SINCE_SQL = f"""
SELECT CASE
  WHEN EXISTS (SELECT 1 FROM irrigation_manual_executions m
                WHERE m.tenant_id = $1 AND m.field_id = $2
                  AND (m.state = 'started' OR m.started_at >= $3 OR m.stopped_at >= $3
                       OR m.confirmed_at >= $3))
    OR EXISTS (SELECT 1 FROM irrigation_runs i
                WHERE i.tenant_id = $1 AND i.field_id = $2
                  AND NOT (i.status = 'completed' AND i.volume_mm IS NOT DISTINCT FROM 0)
                  AND COALESCE(i.stopped_at, {run_closed_sql("i")}, 'infinity') >= $3)
       THEN 'field_irrigated_by_hand_since'
  WHEN EXISTS (SELECT 1 FROM device_commands_log l
                WHERE l.tenant_id = $1 AND lower(btrim(l.command)) = ANY($5::text[])
                  AND GREATEST(l.sent_at, l.published_at, l.device_acked_at) >= $3
                  AND (l.device_id = $6 OR l.payload ->> 'field_id' = $2)
                  AND (l.payload ->> 'execution_plan_id' IS DISTINCT FROM $4
                       OR l.triggered_by IS DISTINCT FROM 'decision_dispatch')
                  AND COALESCE(l.delivery_state, 'untracked') <> ALL($7::text[])
                  AND NOT COALESCE(l.delivery_state = 'publish_failed'
                                   AND l.delivery_reason = 'not_handed_to_broker', false)
                  AND NOT (l.delivery_state IS NULL AND l.status = ANY($8::text[]))
              ) THEN 'field_valve_opened_by_another_command'
  WHEN EXISTS (SELECT 1 FROM water_ledger w
                WHERE w.field_id = $2
                  AND (w.created_at >= $3
                       AND (w.created_by IS DISTINCT FROM $9
                            OR w.irrigation_reported_by !~ '^(manual_)?as_applied:')
                       OR w.updated_at >= $3 AND w.created_by IS DISTINCT FROM $9
                       AND w.irrigation_reported_by IS NOT NULL))
    OR EXISTS (SELECT 1 FROM farm_water_records f JOIN farm_operation_ledger o
                   ON o.tenant_id = f.tenant_id AND o.operation_id = f.operation_id
                WHERE f.tenant_id = $1 AND f.field_id = $2 AND o.status = 'completed'
                  AND f.water_volume_m3 IS DISTINCT FROM 0
                  AND f.record_date >= $3::date - {LEDGER_CHAIN_WINDOW}
                  AND GREATEST(f.created_at, o.updated_at) >= $3)
       THEN 'field_water_stated_since' END
"""
# Rain on the field since the decision ($3), more than ``$4`` of the day's ET0. Only rain that fell:
# what a person reported since, or what a gauge on the field measured. A forecast is not counted, and
# the decision had it. A gauge's readings are added up: one that sends its running total instead is
# counted more than once, which stops the run sooner. One that was off the network counts when its
# reading arrived, as far as the day before the decision: the decision did not know it.
_EFFECTIVE_RAIN_SINCE_SQL = f"""
SELECT EXISTS (
         SELECT 1 FROM water_ledger w
          WHERE w.field_id = $2 AND w.rain_source IS NULL
            AND w.rain_mm > $4::float8 * COALESCE(w.et0_mm, 0)
            AND w.ledger_date >= ($3::timestamptz)::date - {LEDGER_CHAIN_WINDOW}
            AND (w.rain_provenance ->> 'stated_at')::timestamptz >= $3::timestamptz)
    OR COALESCE((SELECT sum(t.value) FROM iot_devices d
                   JOIN device_telemetry t
                     ON t.tenant_id = d.tenant_id AND t.device_id = d.device_id
                  WHERE d.tenant_id = $1 AND d.field_id = $2 AND t.sensor_type = 'rainfall'
                    AND t.value > 0 AND t.recorded_at >= $3::timestamptz - interval '1 day'
                    AND GREATEST(t.recorded_at, t.received_at) >= $3::timestamptz), 0)
       > $4::float8 * COALESCE((SELECT l.et0_mm FROM water_ledger l
                                 WHERE l.field_id = $2 AND l.et0_mm IS NOT NULL
                                   AND l.ledger_date >= ($3::timestamptz)::date - 1
                                   AND l.ledger_date <= $5::date
                                 ORDER BY l.ledger_date DESC LIMIT 1), 0)
"""
# The field's opened runs whose volume no balance has booked.
_UNBOOKED_RUNS_SQL = """
SELECT r.execution_plan_id AS plan_id, COALESCE(o.closed, r.planned_end_at) AS ended,
       o.closed IS NOT NULL AS closed
  FROM as_applied_irrigation_runs r
  JOIN LATERAL (
       SELECT min(c.observed_at) FILTER (WHERE c.state = 'running') AS opened,
              max(c.observed_at) FILTER (WHERE c.state = 'completed') AS closed
         FROM as_applied_irrigation_receipts c
        WHERE c.tenant_id = r.tenant_id AND c.run_id = r.id) o ON o.opened IS NOT NULL
 WHERE r.tenant_id = $1 AND r.field_id = $2 AND r.application_profile = 'fixed_block_valve'
   AND NOT EXISTS (SELECT 1 FROM irrigation_water_ledger_reconciliations w
                    WHERE w.tenant_id = r.tenant_id AND w.run_id = r.id
                      AND w.status = 'reconciled')
"""
# A person's balance for the day a run ended or a later one, entered before the run ended ($2). The
# ledger dates a balance by when its figure first appeared, or a new note with it (_NEW_BALANCE):
# the same entry sent again keeps its time.
_STATED_BEFORE_SQL = """
SELECT l.ledger_date, l.depletion_mm::float8 AS depletion_mm, l.created_at AS stated_at
  FROM water_ledger l
 WHERE l.field_id = $1 AND l.depletion_mm IS NOT NULL AND l.created_at < $2
   AND l.ledger_date >= ($2::timestamptz AT TIME ZONE $3)::date
   AND l.ledger_date <= (now() AT TIME ZONE $3)::date + 1
   AND l.created_by IS DISTINCT FROM $4 AND COALESCE(l.decision, '') <> ALL($5::text[])
 ORDER BY l.ledger_date DESC LIMIT 1
"""
# Every opening an automatic reservation still holds water for, with the latest record of it that
# the actuator wrote (all null when there is none). The command log is read once for all of them.
_WATER_STILL_HELD_SQL = """
WITH h AS MATERIALIZED (
  SELECT DISTINCT ON (r.execution_ref_id) r.execution_ref_id AS authorization_id,
         e.payload ->> 'execution_plan_id' AS execution_plan_id,
         e.payload ->> 'field_id' AS field_id, e.occurred_at AS held_since,
         r.reservation_id, r.state, upper(r.active_interval) AS ends_at
    FROM irrigation_resource_reservations r
    JOIN irrigation_resource_reservation_events e
      ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
     AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'requested'
   WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request'
     AND r.state IN ('reserved', 'active')
   ORDER BY r.execution_ref_id, e.occurred_at),
l AS (
  SELECT DISTINCT ON (x.payload ->> 'execution_plan_id')
         x.payload ->> 'execution_plan_id' AS plan_id,
         x.command_id, x.delivery_state, x.delivery_reason, x.ack_deadline,
         x.payload ->> 'run_opening' AS run_opening
    FROM device_commands_log x
   WHERE x.tenant_id = $1 AND lower(btrim(x.command)) = ANY($2::text[])
     AND x.payload ->> 'execution_plan_id' IN (SELECT execution_plan_id FROM h)
   ORDER BY x.payload ->> 'execution_plan_id', x.log_id DESC)
SELECT h.*, l.command_id, l.delivery_state, l.delivery_reason, l.ack_deadline, l.run_opening
  FROM h LEFT JOIN l ON l.plan_id = h.execution_plan_id
"""
# Every OPEN the actuator has on record for a sealed run (ADR-0060), with its number.
_RUN_COMMANDS_SQL = """
SELECT COALESCE(l.payload ->> 'run_opening', '?') AS opening, l.delivery_state, l.ack_deadline,
       l.delivery_reason,
       COALESCE(l.delivery_state = ANY($4::text[]) OR (l.delivery_state = 'publish_failed'
                AND l.delivery_reason = 'not_handed_to_broker'), false) AS never_ran
  FROM device_commands_log l
 WHERE l.tenant_id = $1 AND l.payload ->> 'execution_plan_id' = $2
   AND lower(btrim(l.command)) = ANY($3::text[])
 ORDER BY l.log_id
"""
# The record of each opening of a run: its verified volume, and what a later reading said. The well
# asks what flowed; whether the field's own balance could take it ('persisted') is not its question.
_RUN_BOOKINGS_SQL = """
SELECT COALESCE(to_jsonb(r) ->> 'run_opening', '?') AS opening,
       r.field_id, r.season_id, r.planned_start_at, r.planned_end_at,
       COALESCE(w.status IN ('reconciled', 'persisted'), false) AS booked,
       w.applied_volume_m3::numeric AS m3,
       w.payload ->> 'volume_quality' AS quality,
       (w.payload #>> '{truth,actual_start_at}')::timestamptz AS started,
       (w.payload #>> '{truth,actual_end_at}')::timestamptz AS ended,
       l.m3 AS later_m3, l.quality AS later_quality, l.refused AS later_refused
  FROM as_applied_irrigation_runs r
  LEFT JOIN irrigation_water_ledger_reconciliations w
    ON w.tenant_id = r.tenant_id AND w.run_id = r.id
  LEFT JOIN LATERAL (
       SELECT (t.snapshot ->> 'actual_volume_m3')::numeric AS m3,
              t.snapshot ->> 'volume_quality' AS quality,
              t.blocking_reasons - 'LATE_EVIDENCE_AFTER_BOOKING' AS refused
         FROM canonical_as_applied_irrigation_truths t
        WHERE t.tenant_id = r.tenant_id AND t.run_id = r.id
          AND t.blocking_reasons ? 'LATE_EVIDENCE_AFTER_BOOKING'
        ORDER BY t.created_at DESC LIMIT 1) l ON true
 WHERE r.tenant_id = $1 AND r.authorization_id = $2 AND r.application_profile = 'fixed_block_valve'
 ORDER BY r.created_at
"""
# Has the actuator any record of an OPEN of this plan, or of this request?
_OPENING_ON_RECORD_SQL = """
SELECT EXISTS (SELECT 1 FROM device_commands_log l
                WHERE l.tenant_id = $1 AND lower(btrim(l.command)) = ANY($4::text[])
                  AND (l.payload ->> 'execution_plan_id' = $2 OR l.command_id = $3))
"""
# The attempt event sits on the charged row, so this names the water one plan still holds.
_HELD_FOR_PLAN_SQL = """
SELECT DISTINCT r.reservation_id, r.state
  FROM irrigation_resource_reservations r
  JOIN irrigation_resource_reservation_events e
    ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
   AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'requested'
 WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request'
   AND r.state IN ('reserved', 'active') AND e.payload ->> 'execution_plan_id' = $2
"""
# Booked runs whose reservation is not settled yet (a fault, or a share since raised), however old:
# the sweep's own search does not look for them. Same columns as that search. The openings of a
# sealed run hold their water together until the run is over: ``settle_ended_run``.
_BOOKED_BUT_HELD_SQL = """
SELECT DISTINCT l.command_id, l.device_id, l.device_acked_at,
       l.payload ->> 'execution_plan_id' AS execution_plan_id, l.payload ->> 'field_id' AS field_id,
       NULL::text AS run_opening, r.id::text AS run_id
  FROM irrigation_resource_reservations q
  JOIN as_applied_irrigation_runs r
    ON r.tenant_id = q.tenant_id AND r.authorization_id = q.execution_ref_id
  JOIN irrigation_water_ledger_reconciliations w
    ON w.tenant_id = r.tenant_id AND w.run_id = r.id AND w.status = 'reconciled'
  JOIN device_commands_log l
    ON l.tenant_id = r.tenant_id AND l.device_id = r.actuator_device_id
   AND l.payload ->> 'execution_plan_id' = r.execution_plan_id
   AND l.payload ->> 'run_opening' IS NULL
 WHERE q.tenant_id = $1 AND q.execution_ref_type = 'execution_request'
   AND q.state IN ('reserved', 'active')
   AND l.triggered_by = 'decision_dispatch' AND l.delivery_state = 'device_acked'
   AND l.device_acked_at IS NOT NULL AND l.command_id IS NOT NULL
   AND lower(btrim(l.command)) = ANY($2::text[])
"""
# Does anything on record say where the field's water comes from in a window (any kind of source)?
_WATER_SOURCE_RECORDED_SQL = """
SELECT EXISTS (SELECT 1 FROM field_irrigation_source_assignments a
                WHERE a.tenant_id = $1::uuid AND a.field_id = $2 AND a.status = 'active'
                  AND a.valid_from < $5 AND (a.valid_to IS NULL OR a.valid_to > $4))
    OR COALESCE((SELECT g.well_id IS NOT NULL FROM canonical_irrigation_capability_graphs g
                  WHERE g.tenant_id = $1::uuid AND g.field_id = $2 AND g.season_id = $3
                  ORDER BY g.created_at DESC LIMIT 1), false)
"""
# Runs that opened with no reservation ever made (the flag was off): their own as-applied record is
# the only record, so it is read where it is instead of being copied. One row per run and aquifer
# the field drew on while the valve was open. An accepted figure counts, or a later meter reading
# above it; until there is one, or when zero is not proven, the planned volume does. A field no
# assignment ties to a well then draws on the well its season's capability graph names, which is
# how ``aquifer_allocation_blocker`` decides that it is a well field: the newest graph made before
# the run ended, whatever a later one says. Made only afterwards, the first one still speaks: water
# is never counted nowhere because the paper came late.
_UNRESERVED_USE_SQL = """
SELECT DISTINCT u.id, b.shared_resource_ref AS aquifer_id, u.m3
  FROM (SELECT r.id, r.tenant_id, r.field_id, r.season_id, o.opened,
               COALESCE(GREATEST(o.closed, o.opened), r.planned_end_at) AS ended,
               CASE WHEN w.run_id IS NULL OR (w.applied_volume_m3 = 0
                         AND w.payload ->> 'volume_quality' IS DISTINCT FROM 'measured_meter')
                    THEN r.planned_volume_m3::numeric
                    ELSE GREATEST(w.applied_volume_m3::numeric, (
                         SELECT max((t.snapshot ->> 'actual_volume_m3')::numeric) FROM canonical_as_applied_irrigation_truths t
                          WHERE t.tenant_id = r.tenant_id AND t.run_id = r.id
                            AND t.snapshot ->> 'volume_quality' = 'measured_meter'
                            AND t.blocking_reasons = '["LATE_EVIDENCE_AFTER_BOOKING"]'::jsonb))
               END AS m3
          FROM as_applied_irrigation_runs r
          JOIN LATERAL (
               SELECT min(c.observed_at) FILTER (WHERE c.state = 'running') AS opened,
                      max(c.observed_at) FILTER (WHERE c.state = 'completed') AS closed
                 FROM as_applied_irrigation_receipts c
                WHERE c.tenant_id = r.tenant_id AND c.run_id = r.id) o ON o.opened IS NOT NULL
          LEFT JOIN irrigation_water_ledger_reconciliations w
            ON w.tenant_id = r.tenant_id AND w.run_id = r.id
         WHERE r.tenant_id = $1 AND r.application_profile = 'fixed_block_valve'
           AND ($2::text IS NULL OR r.authorization_id = $2)
           AND ($4::timestamptz IS NULL OR (o.opened >= $4 AND o.opened < $5))
           AND NOT EXISTS (SELECT 1 FROM irrigation_resource_reservations q
                            WHERE q.tenant_id = r.tenant_id
                              AND q.execution_ref_type = 'execution_request'
                              AND q.execution_ref_id = r.authorization_id)) u
 CROSS JOIN LATERAL (
       SELECT a.water_source_id FROM field_irrigation_source_assignments a
         JOIN irrigation_water_sources s ON s.tenant_id = a.tenant_id AND s.id = a.water_source_id
        WHERE a.tenant_id = u.tenant_id AND a.field_id = u.field_id AND a.status = 'active'
          AND s.source_type = 'well'
          AND a.valid_from <= u.ended AND (a.valid_to IS NULL OR a.valid_to > u.opened)
       UNION ALL
       SELECT w.water_source_id
         FROM (SELECT g.well_id FROM canonical_irrigation_capability_graphs g
                WHERE g.tenant_id = u.tenant_id AND g.field_id = u.field_id
                  AND g.season_id = u.season_id
                ORDER BY g.created_at <= u.ended DESC,
                         abs(extract(epoch FROM g.created_at - u.ended)) LIMIT 1) latest
         JOIN irrigation_wells w ON w.tenant_id = u.tenant_id AND w.id = latest.well_id
        WHERE NOT EXISTS (
              SELECT 1 FROM field_irrigation_source_assignments a
                JOIN irrigation_water_sources s
                  ON s.tenant_id = a.tenant_id AND s.id = a.water_source_id
               WHERE a.tenant_id = u.tenant_id AND a.field_id = u.field_id
                 AND a.status = 'active' AND s.source_type = 'well' AND a.valid_from <= u.ended
                 AND (a.valid_to IS NULL OR a.valid_to > u.opened))) d
  JOIN irrigation_water_allocations b
    ON b.tenant_id = u.tenant_id AND b.water_source_id = d.water_source_id
   AND b.budget_kind IS NOT NULL AND b.quota_period @> u.opened
 WHERE $3::text IS NULL OR b.shared_resource_ref = $3
 ORDER BY 2
"""
# The wells the field draws on in a window: is each the charged one, and whose aquifer is it?
_FIELD_WELLS_SQL = """
SELECT DISTINCT COALESCE(a.water_source_id = n.water_source_id, false) AS charged,
       (SELECT b.shared_resource_ref FROM irrigation_water_allocations b
         WHERE b.tenant_id = a.tenant_id AND b.water_source_id = a.water_source_id
           AND b.budget_kind IS NOT NULL AND b.quota_period @> $4::timestamptz) AS aquifer_id
  FROM irrigation_resource_reservations r
  JOIN irrigation_hydraulic_nodes n ON n.tenant_id = r.tenant_id AND n.id = r.resource_node_id
  JOIN field_irrigation_source_assignments a
    ON a.tenant_id = r.tenant_id AND a.field_id = $3 AND a.status = 'active'
   AND a.valid_from <= $5 AND (a.valid_to IS NULL OR a.valid_to > $4)
  JOIN irrigation_water_sources s
    ON s.tenant_id = a.tenant_id AND s.id = a.water_source_id AND s.source_type = 'well'
 WHERE r.tenant_id = $1 AND r.reservation_id = $2
 ORDER BY 2
"""
# Real use the budget row does not hold, per aquifer: see ``unbooked_automatic_use_m3``. What a
# person stated and nothing settled counts as last stated: a typing error does not stay on the well.
_UNBOOKED_USE_SQL = """
SELECT COALESCE(sum(GREATEST(used.m3 - CASE
         WHEN r.aquifer_settled_proven_m3 IS NOT NULL
           THEN CASE WHEN charge.aquifer_id = $2 THEN r.aquifer_settled_proven_m3 ELSE used.m3 END
         WHEN charge.aquifer_id = $2 AND r.state IN ('reserved', 'active')
           THEN r.reserved_flow_m3h * extract(epoch FROM
                upper(r.active_interval) - lower(r.active_interval))::numeric / 3600
         ELSE 0 END, 0)), 0)
  FROM (SELECT v.reservation_id,
               COALESCE(max((v.payload ->> 'measured_m3')::numeric)
                          FILTER (WHERE v.payload ->> 'statement' IS NULL OR v.last_statement),
                        max((v.payload ->> 'estimated_m3')::numeric)) AS m3
          FROM (SELECT u.*, u.payload ->> 'statement' = (
                       SELECT e.event_id::text FROM irrigation_resource_reservation_events e
                         JOIN irrigation_resource_reservations h
                           ON h.tenant_id = e.tenant_id AND h.reservation_id = e.reservation_id
                          AND h.aquifer_settled_proven_m3 IS NULL
                        WHERE e.tenant_id = u.tenant_id AND e.reservation_id = u.reservation_id
                          AND e.event_type = 'reserved'
                          AND e.payload ->> 'attempt_state' = 'stated_by_person'
                        ORDER BY e.occurred_at DESC LIMIT 1) AS last_statement
                  FROM irrigation_resource_reservation_events u
                 WHERE u.tenant_id = $1 AND u.event_type = 'activated'
                   AND u.payload ->> 'aquifer_id' = $2
                   AND (u.payload ->> 'counts_at')::timestamptz >= $3
                   AND (u.payload ->> 'counts_at')::timestamptz < $4) v
         GROUP BY v.reservation_id) used
  JOIN irrigation_resource_reservations r
    ON r.tenant_id = $1 AND r.reservation_id = used.reservation_id
  JOIN hydraulic_capacity_evaluations e
    ON e.tenant_id = r.tenant_id AND e.evaluation_id = r.evaluation_id
 CROSS JOIN LATERAL (SELECT e.derating_factors -> 'period_volume_budgets'
         -> (r.resource_node_id::text) ->> 'shared_resource_id' AS aquifer_id) charge
"""
_APPROVAL_NOT_STANDING = "AQUIFER_USE_APPROVAL_NOT_STANDING"
_APPROVAL_FLAG_SQL = """
SELECT EXISTS (SELECT 1 FROM irrigation_resource_reservation_events
                WHERE tenant_id = $1 AND reservation_id = $2 AND payload -> 'flags' ? $3)
"""
# Read only, for the last check before a publish: no row lock, so it runs in a read-only snapshot.
_PREOPEN_SQL = """
SELECT r.evaluation_id, r.state, lower(r.active_interval) AS starts_at,
       upper(r.active_interval) AS ends_at, r.aquifer_settled_proven_m3,
       e.derating_factors -> 'period_volume_budgets'
         -> (r.resource_node_id::text) ->> 'shared_resource_id' AS shared_resource_id,
       EXISTS (
           SELECT 1 FROM irrigation_resource_reservation_events q
            WHERE q.tenant_id = r.tenant_id AND q.reservation_id = r.reservation_id
              AND q.event_type = 'reserved' AND q.payload ->> 'attempt_state' = 'requested'
              AND q.payload ->> 'field_id' = $3 AND q.payload ->> 'target_id' = $4
              AND NOT EXISTS (
                  SELECT 1 FROM irrigation_resource_reservation_events d
                   WHERE d.tenant_id = q.tenant_id AND d.reservation_id = q.reservation_id
                     AND d.payload ->> 'attempt_state' = 'refused'
                     AND d.payload ->> 'attempt_id' = q.payload ->> 'attempt_id')
       ) AS for_this_opening,
       EXISTS (
           SELECT 1 FROM irrigation_hydraulic_nodes n
             JOIN field_irrigation_source_assignments a
               ON a.tenant_id = n.tenant_id AND a.water_source_id = n.water_source_id
            WHERE n.tenant_id = r.tenant_id AND n.id = r.resource_node_id
              AND a.field_id = $3 AND a.status = 'active'
              AND a.valid_from <= $5 AND (a.valid_to IS NULL OR a.valid_to >= $6)
       ) AND NOT EXISTS (
           SELECT 1 FROM field_irrigation_source_assignments a
             JOIN irrigation_water_sources s
               ON s.tenant_id = a.tenant_id AND s.id = a.water_source_id AND s.source_type = 'well'
             JOIN irrigation_hydraulic_nodes n
               ON n.tenant_id = r.tenant_id AND n.id = r.resource_node_id
            WHERE a.tenant_id = r.tenant_id AND a.field_id = $3 AND a.status = 'active'
              AND a.valid_from <= $6 AND (a.valid_to IS NULL OR a.valid_to > $5)
              AND a.water_source_id IS DISTINCT FROM n.water_source_id
       ) AS from_the_fields_well
  FROM irrigation_resource_reservations r
  JOIN hydraulic_capacity_evaluations e
    ON e.evaluation_id = r.evaluation_id AND e.tenant_id = r.tenant_id
 WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request'
   AND r.execution_ref_id = $2
"""


class AutomaticReservationRefused(Exception):  # noqa: N818 — a refusal with a named reason
    """The automatic command may not be requested; ``str(exc)`` is the named reason.

    ``detail`` is what the caller is told: the reason, and beside it what a person can do
    (``message_ar``) where one can.
    """

    def __init__(
        self, reason: str, status_code: int = 409, *, to_do: dict[str, Any] | None = None
    ) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.detail = {"code": reason, **to_do} if to_do else reason


class FieldWaterAlreadyHeld(AutomaticReservationRefused):
    """The field's water is held for another opening: ``plan_id`` of ``authorization_id``."""

    def __init__(self, authorization_id: str, plan_id: str, to_do: dict[str, Any]) -> None:
        super().__init__("AQUIFER_FIELD_WATER_ALREADY_HELD", to_do=to_do)
        self.authorization_id, self.plan_id = authorization_id, plan_id


@dataclass(frozen=True)
class HeldReservation:
    """The live reservation one execute attempt relies on."""

    tenant_id: str
    dispatch_authorization_id: str
    execution_plan_id: str
    attempt_id: UUID
    window_ends_at: datetime
    evidence: dict[str, Any]


def automatic_reservation_enabled() -> bool:
    return env_bool(RESERVATION_FLAG, False)


async def _reservations_possible(conn: Any) -> bool:
    """May this tenant hold an automatic reservation, and can it be read?

    With the flag off the answer never depends on the reservations table being there or readable.
    """
    if not await conn.fetchval(_SCHEMA_READY_SQL):
        return False
    if automatic_reservation_enabled():
        return True
    if not await conn.fetchval(_READABLE_SQL):
        logger.warning("automatic irrigation reservations cannot be read; none is settled here")
        return False
    return bool(await conn.fetchval(_ANY_RESERVATION_SQL))


async def opened_without_a_recorded_source(conn: Any, *, plan: Any) -> bool:
    """While the flag is on: did this run open a field no record gives a water source?

    Such a field is served as before, because no record says it draws on a well. The run's
    as-applied truth names it (``WATER_SOURCE_NOT_ON_RECORD``), so these openings can be audited.
    """
    if not automatic_reservation_enabled():
        return False
    return not await conn.fetchval(
        _WATER_SOURCE_RECORDED_SQL,
        str(plan.tenant_id),
        plan.field_id,
        plan.season_id,
        _instant(plan.planned_start_at),
        _instant(plan.planned_end_at),
    )


# ── what the request is, decided without any read ───────────────────────────────────────────
def _command_layers(command_payload: Any) -> list[dict[str, Any]]:
    """The command envelope and its nested ``payload``: the two places the actuator reads."""
    if not isinstance(command_payload, dict):
        return []
    inner = command_payload.get("payload")
    return [command_payload, inner] if isinstance(inner, dict) else [command_payload]


def may_open_water(command_payload: Any) -> bool:
    """False only when every command named in the envelope is a close/stop (both keys and layers).

    The same rule as decision-service's ``_opens_water``: an unknown or missing command may open.
    """
    from shared.actuation_killswitch import is_safe_direction

    commands = [
        layer[key]
        for layer in _command_layers(command_payload)
        for key in ("command", "cmd")
        if layer.get(key) not in (None, "")
    ]
    return not commands or not all(is_safe_direction(command) for command in commands)


def reservation_applies(request: dict[str, Any], *, plan_zones: Any = None) -> bool:
    """Can this execution request put water on a field?

    The first check uses the request alone. Only the owner's plan can confirm a multiword place.

    A machine request applies unless it only closes. A human task moves no valve; only an
    ``irrigation`` task is looked at (``manual_irrigation`` has its own governed path), and one
    that only sends a person to stop is no opening.
    decision-service refuses a request whose operation is not the plan's, so the caller cannot
    rename one to slip past.
    """
    from shared.actuation_killswitch import tells_a_person_only_to_stop

    if str(request.get("target_type") or "") == "task":
        return str(
            request.get("operation_type") or ""
        ).strip().lower() == "irrigation" and not tells_a_person_only_to_stop(
            "task", _command_layers(request.get("command_payload")), plan_zones
        )
    return may_open_water(request.get("command_payload"))


# ── the owner's plan ────────────────────────────────────────────────────────────────────────
def _instant(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def approved_depth_mm(constraints: Any) -> Decimal | None:
    """The most the plan approved, in mm: the tightest limit decision-service enforces."""
    limits = []
    for key in ("max_irrigation_mm", "max_amount_mm"):
        value = (constraints or {}).get(key) if isinstance(constraints, dict) else None
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        number = Decimal(str(value))
        if not number.is_finite() or number <= 0:
            return None
        limits.append(number)
    return min(limits) if limits else None


def planned_volume_m3(constraints: Any, area_ha: Any) -> Decimal:
    """Approved depth over the registered field area (1 mm on 1 ha is 10 m³), rounded up."""
    depth = approved_depth_mm(constraints)
    if depth is None:
        raise AutomaticReservationRefused("AQUIFER_PLANNED_VOLUME_UNPROVEN")
    area = Decimal(str(area_ha)) if area_ha is not None else Decimal(0)
    if not area.is_finite() or area <= 0:
        raise AutomaticReservationRefused("AQUIFER_FIELD_AREA_UNPROVEN")
    return (depth * area * 10).quantize(Decimal("0.001"), rounding=ROUND_CEILING)


#: decision-service signs no number from here on (``_stored_as_is``).
_SIGNED_BELOW = Decimal(10) ** 16


def _signed_amount(terms: dict[str, Any], key: str) -> Decimal:
    value = terms.get(key)
    if isinstance(value, int | float) and not isinstance(value, bool):
        amount = Decimal(str(value))
        if amount.is_finite() and 0 < amount < _SIGNED_BELOW:
            return amount
    raise AutomaticReservationRefused("AQUIFER_PLANNED_VOLUME_UNPROVEN")


def signed_reservation_volume(
    plan: dict[str, Any], *, tenant_id: str, target_id: str, area_ha: Any
) -> Decimal | None:
    """ADR-0060 reserves the signed gross target, before whole-second valve rounding.

    The decision owner checked the arithmetic and signed terms when it accepted this
    plan. Never recover a signed volume from an OPEN payload or a legacy depth.
    """
    from shared import automatic_irrigation_run as run

    terms = plan.get("constraints")
    terms = terms if isinstance(terms, dict) else {}
    if str(plan.get("operation_type") or "").strip().lower() != run.OPERATION:
        if (
            terms.get("schema_version") == run.SCHEMA_VERSION
            or "target_volume_m3" in terms
            or "planned_volume_m3" in terms
        ):
            raise AutomaticReservationRefused("AQUIFER_MIXED_PLAN_CONTRACTS")
        return None
    if (
        terms.get("schema_version") != run.SCHEMA_VERSION
        or {"max_irrigation_mm", "max_amount_mm"} & terms.keys()
    ):
        raise AutomaticReservationRefused("AQUIFER_MIXED_PLAN_CONTRACTS")
    if (
        plan.get("authoritative") is not True
        or plan.get("bound") is not True
        or plan.get("review_state") != "approved"
    ):
        raise AutomaticReservationRefused("AQUIFER_SIGNED_APPROVAL_REQUIRED")
    if (
        not tenant_id
        or plan.get("tenant_id") != tenant_id
        or terms.get("tenant_id") != tenant_id
        or not target_id
        or terms.get("actuator_device_id") != target_id
        or plan.get("target_zone_ids")
        or any(
            not plan.get(key) or plan[key] != terms.get(key) for key in ("field_id", "season_id")
        )
        or any(
            _instant(plan.get(a)) is None or _instant(plan[a]) != _instant(terms.get(b))
            for a, b in (("planned_start", "valid_from"), ("planned_end", "valid_until"))
        )
    ):
        raise AutomaticReservationRefused("AQUIFER_SIGNED_SCOPE_MISMATCH")

    if area_ha is None or _signed_amount(terms, "irrigated_area_ha") != Decimal(str(area_ha)):
        raise AutomaticReservationRefused("AQUIFER_SIGNED_AREA_MISMATCH")
    approved = _signed_amount(terms, "target_volume_m3")
    if _signed_amount(terms, "planned_volume_m3") > approved:
        raise AutomaticReservationRefused("AQUIFER_PLANNED_VOLUME_UNPROVEN")
    return approved


def _authorization_correlation(tenant_id: str, dispatch_authorization_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"dispatch-authorization:{tenant_id}:{dispatch_authorization_id}")


async def _lock_authorization(conn: Any, tenant_id: str, dispatch_authorization_id: str) -> None:
    await conn.execute(
        _LOCK_SQL, f"automatic-irrigation-reservation:{tenant_id}:{dispatch_authorization_id}"
    )


async def _groups(conn: Any, tenant_id: str, dispatch_authorization_id: str) -> list[list[Any]]:
    """The authorization's reservations, one list per evaluation (one hydraulic path)."""
    groups: dict[Any, list[Any]] = {}
    for row in await execution_reservations(
        conn,
        tenant_id=tenant_id,
        execution_ref_type=AUTOMATIC_RESERVATION_REF_TYPE,
        execution_ref_id=dispatch_authorization_id,
    ):
        groups.setdefault(row["evaluation_id"], []).append(row)
    return list(groups.values())


def _charged(rows: list[Any]) -> Any | None:
    charged = [row for row in rows if row["shared_resource_id"]]
    if len(charged) > 1:
        raise AutomaticReservationRefused("AQUIFER_AUTOMATIC_RESERVATION_AMBIGUOUS")
    return charged[0] if charged else None


def _current_group(groups: list[list[Any]]) -> tuple[list[Any], Any] | None:
    """The one group that holds, or was settled for, this authorization's water."""
    current = []
    for rows in groups:
        charged = _charged(rows)
        if charged is not None and (
            charged["state"] in ("reserved", "active")
            or charged["aquifer_settled_proven_m3"] is not None
        ):
            current.append((rows, charged))
    if len(current) > 1:
        raise AutomaticReservationRefused("AQUIFER_AUTOMATIC_RESERVATION_AMBIGUOUS")
    return current[0] if current else None


async def _field_wells(
    conn: Any, tenant_id: str, charged: Any, field_id: str, *, start: datetime, end: datetime
) -> list[Any]:
    """Only the charged well, once, means the field draws on what was reserved."""
    return list(
        await conn.fetch(
            _FIELD_WELLS_SQL, UUID(tenant_id), charged["reservation_id"], field_id, start, end
        )
    )


async def _record_event(
    conn: Any,
    held: HeldReservation,
    reservation_id: Any,
    *,
    causation_id: UUID,
    payload: dict[str, Any],
) -> None:
    await conn.execute(
        _RECORD_EVENT_SQL,
        UUID(held.tenant_id),
        reservation_id,
        "reserved",
        causation_id,
        _authorization_correlation(held.tenant_id, held.dispatch_authorization_id),
        json.dumps(
            {
                "attempt_id": str(held.attempt_id),
                "dispatch_authorization_id": held.dispatch_authorization_id,
                "execution_plan_id": held.execution_plan_id,
                **payload,
            }
        ),
    )


# ── reserve before asking the owner ─────────────────────────────────────────────────────────
async def _plan_fields(conn: Any, tenant_id: str, plan: dict[str, Any]) -> list[str]:
    """The plan's field: the decision's, or what its approved zones resolve to. Never the body."""
    if plan.get("field_id"):
        return [str(plan["field_id"])]
    zones = sorted({str(z).strip() for z in plan.get("target_zone_ids") or [] if z})
    rows = await conn.fetch(_ZONE_FIELDS_SQL, tenant_id, zones) if zones else []
    if not rows or any(row["field_id"] is None for row in rows):
        raise AutomaticReservationRefused("AQUIFER_TARGET_FIELD_UNRESOLVED")
    return sorted({row["field_id"] for row in rows})


async def _hold_water(
    conn: Any,
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    request: dict[str, Any],
    plan: dict[str, Any],
    now: datetime,
) -> HeldReservation | list[str]:
    """Reserve, or reuse, the authorization's water; else the flags of an opening without one."""
    from api.canonical_well_capability import AQUIFER_ALLOCATION_UNVERIFIED
    from api.idempotency import WriteInProgress
    from api.irrigation_activation_gate import IrrigationActivationNotEnabled, ask_before_locking
    from api.irrigation_source_binding import (
        aquifer_allocation_blocker,
        lock_field_water_sources,
    )
    from api.lab_store import soil_opening_blocker

    fields = await _plan_fields(conn, tenant_id, plan)
    for field_id in fields:
        if reason := await soil_opening_blocker(conn, tenant_id=tenant_id, field_id=field_id):
            raise AutomaticReservationRefused(reason.upper())
    planned_start, planned_end = (
        _instant(plan.get("planned_start")),
        _instant(plan.get("planned_end")),
    )
    start = max(now, planned_start) if planned_start is not None else now
    # A closed or open-ended window still has to be classified: is this a well field at all?
    until = planned_end if planned_end is not None and planned_end > start else start + timedelta(1)

    async def any_on_well() -> bool:
        found = False
        for field_id in fields:
            blocker = await aquifer_allocation_blocker(
                conn,
                field_id,
                tenant_id=tenant_id,
                season_id=plan.get("season_id"),
                start=start,
                end=until,
            )
            if blocker == AQUIFER_ALLOCATION_UNVERIFIED:
                found = True
            elif blocker is not None:
                raise AutomaticReservationRefused(blocker)
        return found

    # Asked before the locks; its answer counts only if water is reserved below.
    gate = await ask_before_locking() if await any_on_well() else None
    try:
        for field_id in fields:  # sorted, and before the authorization, dose and aquifer locks
            await lock_field_water_sources(conn, tenant_id, field_id)
    except WriteInProgress as exc:
        raise AutomaticReservationRefused("AQUIFER_FIELD_SOURCE_BEING_CHANGED", 503) from exc
    on_well = await any_on_well()
    schema_ready = await conn.fetchval(_SCHEMA_READY_SQL)
    current = None
    if schema_ready:
        await _lock_authorization(conn, tenant_id, dispatch_authorization_id)
        groups = await _groups(conn, tenant_id, dispatch_authorization_id)
        current = _current_group(groups)
    if current is None and str(request.get("target_type")) != "task":
        # A machine's run is settled on a whole field, even from a canal: a zone has no area of its
        # own to charge. Water already held is not given up here, its retry goes on to the owner;
        # and nothing measures a person's task, so it has nothing to settle.
        if len(fields) != 1:
            raise AutomaticReservationRefused("AQUIFER_TARGET_FIELD_AMBIGUOUS")
        if any(str(zone) != fields[0] for zone in plan.get("target_zone_ids") or []):
            raise AutomaticReservationRefused("target_zone_mismatch")
    if current is None and not on_well:
        unrecorded = [
            field_id
            for field_id in fields
            if not await conn.fetchval(
                _WATER_SOURCE_RECORDED_SQL,
                tenant_id,
                field_id,
                plan.get("season_id"),
                start,
                until,
            )
        ]
        if not unrecorded:
            return []
        logger.warning(
            "automatic irrigation opening without a reservation: %s tenant=%s fields=%s"
            " authorization=%s",
            WATER_SOURCE_NOT_ON_RECORD,
            tenant_id,
            unrecorded,
            dispatch_authorization_id,
        )
        return [WATER_SOURCE_NOT_ON_RECORD]
    if not schema_ready:
        raise AutomaticReservationRefused("AQUIFER_RESERVATION_SCHEMA_V298_V316_REQUIRED")
    if str(request.get("target_type")) == "task":
        # Nothing measures a task's water, so a reservation could never be settled.
        raise AutomaticReservationRefused("AQUIFER_TASK_IRRIGATION_USES_MANUAL_PATH")
    if len(fields) != 1:
        raise AutomaticReservationRefused("AQUIFER_TARGET_FIELD_AMBIGUOUS")
    plan_id = str(plan["execution_plan_id"])
    named = [
        layer.get("execution_plan_id") for layer in _command_layers(request["command_payload"])
    ]
    if len(named) < 2 or named[1] != plan_id:
        # The as-applied producer binds a command to its plan by the wire payload; without it
        # the water could never be attributed and the reservation never settled.
        raise AutomaticReservationRefused("AQUIFER_COMMAND_NOT_BOUND_TO_PLAN")

    reused = current is not None
    if reused and current[1]["state"] != "reserved":
        # Already started or settled: its request exists, the owner answers the replay.
        return []
    area = await conn.fetchval(_FIELD_AREA_SQL, fields[0])
    signed_volume = None
    # A retry is checked again before it reuses the hold, until the owner's clock must have
    # passed the end too. After that nothing can open: the owner is asked, whatever has
    # changed since, so that the water comes back.
    may_open = not reused or current[1]["ends_at"] + _PLAN_CLOCK_SKEW >= now
    if may_open:
        signed_volume = signed_reservation_volume(
            plan, tenant_id=tenant_id, target_id=request.get("target_id"), area_ha=area
        )
    if reused:
        rows, charged = current
        if may_open and any(row["state"] != "reserved" for row in rows):
            raise AutomaticReservationRefused("AQUIFER_AUTOMATIC_RESERVATION_NOT_LIVE")
        if may_open:
            until = max(now, charged["ends_at"])
            wells = await _field_wells(conn, tenant_id, charged, fields[0], start=now, end=until)
            if [well["charged"] for well in wells] != [True]:
                raise AutomaticReservationRefused("AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION")
        evidence = {
            "evaluation_id": str(charged["evaluation_id"]),
            "reservation_ids": [str(row["reservation_id"]) for row in rows],
            "reserved_from": charged["starts_at"].isoformat(),
            "reserved_until": charged["ends_at"].isoformat(),
            "reserved_flow_m3h": str(charged["reserved_flow_m3h"]),
        }
    else:
        await release_proven_never_ran(conn, tenant_id=tenant_id)
        if planned_end is None:
            raise AutomaticReservationRefused("EXECUTION_WINDOW_UNBOUNDED")
        if planned_end <= start:
            raise AutomaticReservationRefused("EXECUTION_WINDOW_EXPIRED")
        await _refuse_a_second_dose(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=dispatch_authorization_id,
            field_id=fields[0],
            decided_at=plan.get("decided_at"),
            now=now,
        )
        opening_flow = None
        if signed_volume is None:
            volume = planned_volume_m3(plan.get("constraints"), area)
        else:
            # The hold spreads the volume over the window, soaks included. The pump has to carry
            # the valve's own flow, the one this run was signed with.
            volume = signed_volume
            opening_flow = _signed_amount(plan["constraints"], "proven_flow_m3_h").quantize(
                RESERVATION_FLOW_PLACES, rounding=ROUND_CEILING
            )
        if gate is None:  # it became a well field between the two reads: the gate was not asked
            raise AutomaticReservationRefused("AQUIFER_FIELD_SOURCE_BEING_CHANGED", 503)
        try:
            evidence = await reserve_field_volume(
                conn,
                tenant_id=tenant_id,
                field_id=fields[0],
                start=start,
                end=planned_end,
                flow=flow_over_window(volume, start, planned_end),
                execution_ref_type=AUTOMATIC_RESERVATION_REF_TYPE,
                execution_ref_id=dispatch_authorization_id,
                correlation_id=_authorization_correlation(tenant_id, dispatch_authorization_id),
                calculation_model_version=AUTOMATIC_RESERVATION_MODEL_VERSION,
                # The request goes through the governed execute route, not the outbox relay.
                execution_port=ExecutionReservationPort("dispatch-authorization"),
                refusal=AutomaticReservationRefused,
                reason_prefix="AQUIFER_AUTOMATIC",
                activation_guard=gate,
                opening_flow=opening_flow,
                # A released reservation keeps its key forever (v195): number the next one.
                idempotency_key=(
                    f"{AUTOMATIC_RESERVATION_REF_TYPE}:{dispatch_authorization_id}:{len(groups)}"
                ),
            )
        except IrrigationActivationNotEnabled as exc:
            raise AutomaticReservationRefused("IRR_F01_RESERVATION_NOT_ACTIVATED", 403) from exc
        current = _current_group(await _groups(conn, tenant_id, dispatch_authorization_id))
        if current is None:
            raise AutomaticReservationRefused("AQUIFER_AUTOMATIC_RESERVATION_NOT_CHARGED")
        _, charged = current
    held = HeldReservation(
        tenant_id=tenant_id,
        dispatch_authorization_id=dispatch_authorization_id,
        execution_plan_id=plan_id,
        attempt_id=uuid4(),
        window_ends_at=charged["ends_at"],
        evidence={**evidence, "reserved_m3": str(reserved_m3(charged)), "reused": reused},
    )
    await _record_event(
        conn,
        held,
        charged["reservation_id"],
        causation_id=held.attempt_id,
        payload={
            "attempt_state": "requested",
            # What the water was held for: the owner's plan field, and the machine it will move.
            "field_id": fields[0],
            "target_id": str(request.get("target_id") or "").strip(),
        },
    )
    return held


def _local(at: datetime, tz: str) -> str:
    return at.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")


def held_water_to_do(field_id: str, plan_id: str, since: datetime, tz: str) -> dict[str, Any]:
    """Pure: beside ``AQUIFER_FIELD_WATER_ALREADY_HELD``."""
    return {
        "message_ar": (
            f"ماء هذا الحقل محجوز منذ {_local(since, tz)} لأمر فتح سابق (الخطّة {plan_id}) لم يُسجَّل "
            "بعدُ ما آل إليه. يتحرّر وحده حين يُسجَّل تنفيذ الأمر ويُقيَّد ماؤه، أو حين يثبت أنّه لم يُرسَل. "
            "فإن انتهت نافذته ولم يتحرّر فتحقّق من الصمّام والعدّاد في الحقل، ثمّ يصرّح من يحمل تخصّص "
            "الريّ بما وجده (تسوية الماء المحجوز لهذه الخطّة). إدخال الاستنزاف وحده لا يحرّر هذا الحجز."
        ),
        "field_id": field_id,
        "execution_plan_id": plan_id,
        "since": since.isoformat(),
    }


def stale_decision_to_do(field_id: str, plan_id: str, since: datetime, tz: str) -> dict[str, Any]:
    """Pure: beside ``AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED``.

    A decision made within ``_PLAN_CLOCK_SKEW`` after ``since`` is refused too, so it says to wait.
    """
    return {
        "message_ar": (
            f"اتُّخذ هذا القرار قبل أن يُعرف ماء آخر ريّة آليّة لهذا الحقل (الخطّة {plan_id}، عُرف في "
            f"{_local(since, tz)}). انتظر دقيقة على الأقلّ بعد ذلك الوقت، ثمّ أعِد حساب التوصية "
            "واعتمِد قراراً جديداً: القرار الأقرب إليه من دقيقة يُرفض بالسبب نفسه."
        ),
        "field_id": field_id,
        "execution_plan_id": plan_id,
        "since": since.isoformat(),
    }


def unbooked_run_to_do(
    field_id: str, plan_id: str, ended: datetime, tz: str, *, closed: bool, before: Any
) -> dict[str, Any]:
    """Pure: beside ``AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED``.

    ``before``: the person's balance of that day or a later one that was entered before the run
    ended (``_STATED_BEFORE_SQL``). The same entry sent again does not date it anew, because the
    ledger cannot tell a person who repeats it from an outbox, so what to send is named.
    """
    said = [
        f"آخر ريّة آليّة لهذا الحقل (الخطّة {plan_id}) "
        + (
            f"انتهت في {_local(ended, tz)}"
            if closed
            else f"كان انتهاؤها المقرَّر {_local(ended, tz)}"
        )
        + " ولم يُقيَّد حجمها في الميزان، فلا يُعرف كم ماءً أخذ الحقل."
    ]
    if not closed:
        said.append("ولم يؤكِّد صمّامها الإغلاق: أغلِقه وتحقّق منه أوّلاً.")
    said.append(
        "لتحرير الحقل أدخِل الآن استنزافه (depletion_mm) في دفتر الماء ليوم "
        f"{ended.astimezone(ZoneInfo(tz)).date()} أو ليوم بعده، وانتظر دقيقة على الأقلّ، ثمّ أعِد "
        "حساب التوصية واعتمِد قراراً جديداً."
    )
    if before is not None:
        said.append(
            f"والاستنزاف المسجَّل ليوم {before['ledger_date']} ({before['depletion_mm']:g} مم) أُدخل "
            "قبل انتهائها، وإعادة الرقم نفسه وحده لليوم نفسه لا تُحتسب إدخالاً جديداً. فإن لم "
            "يتغيّر الاستنزاف حقّاً فأرسِله مع ملاحظة في الحقل decision لم تُرسَل من قبل، فيها وقت "
            "التحقّق (مثل: «تحقّقتُ بعد الريّة 17:30»)، أو أدخِل استنزاف اليوم التالي له."
        )
    return {
        "message_ar": " ".join(said),
        "field_id": field_id,
        "execution_plan_id": plan_id,
        "since": ended.isoformat(),
        "stated_before": before
        and {
            "ledger_date": before["ledger_date"].isoformat(),
            "depletion_mm": before["depletion_mm"],
            "stated_at": before["stated_at"].isoformat(),
        },
    }


async def _refuse_a_second_dose(
    conn: Any,
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    field_id: str,
    decided_at: Any,
    now: datetime,
    own_plan_id: str | None = None,
) -> None:
    """One automatic dose per field at a time, each decided after the last one's water was known.

    Two sealed runs can answer one deficit (ADR-0060): each is approved and planned on its own and
    fits the share, and only the field shows that the second repeats the first. Nothing in a
    decision says that it saw a run nobody measured, so such a run stops every later one until its
    volume is booked or a person states the field's balance. The lock is held until this
    transaction ends, so a second execute sees the first one's reservation.
    """
    from api.water_ledger_auto import (
        _LEGACY_AS_APPLIED_DECISIONS,
        AUTO_CREATED_BY,
        provisional_automatic_runs,
    )
    from api.water_ledger_compute import ledger_timezone

    await conn.execute(_LOCK_SQL, f"automatic-irrigation-field:{tenant_id}:{field_id}")
    decided = _instant(decided_at)
    if decided is None:
        raise AutomaticReservationRefused("AQUIFER_PLAN_STATE_INCOMPLETE", 503)
    if decided > now + _PLAN_CLOCK_SKEW:
        # Every comparison below would take it for a decision that knows what is recorded later.
        raise AutomaticReservationRefused("AQUIFER_DECISION_DATED_IN_THE_FUTURE")
    # Two services' clocks, and a record is dated when its transaction began: a decision made this
    # close to a record is not proven to have known it.
    row = await conn.fetchrow(
        _OTHER_DOSE_SQL,
        UUID(tenant_id),
        field_id,
        decided - _PLAN_CLOCK_SKEW,
        AUTO_CREATED_BY,
        sorted(_LEGACY_AS_APPLIED_DECISIONS),
        own_plan_id,
        ledger_timezone(),
    )
    if row is None:
        # A balance was stated since each unbooked run. Does the field's balance rest on it, by the
        # rule every irrigation advice reads (one stated for an earlier day holds no later water)?
        unbooked = await conn.fetch(_UNBOOKED_RUNS_SQL, UUID(tenant_id), field_id)
        if unbooked:
            blocking = set((await provisional_automatic_runs(conn, field_id))["blocking"])
            unbooked = [run for run in unbooked if run["plan_id"] in blocking - {own_plan_id}]
        if not unbooked:
            return
        row, why = max(unbooked, key=lambda run: run["ended"]), "unbooked"
    else:
        why = row["why"]
    logger.warning(
        "automatic irrigation refused as a possible second dose: tenant=%s field=%s"
        " authorization=%s other=%s why=%s",
        tenant_id,
        field_id,
        dispatch_authorization_id,
        row["plan_id"],
        why,
    )
    tz = ledger_timezone()
    if why == "held":
        raise FieldWaterAlreadyHeld(
            row["other"],
            row["plan_id"],
            held_water_to_do(field_id, row["plan_id"], row["since"], tz),
        )
    if why == "earlier":
        raise AutomaticReservationRefused(
            "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED",
            to_do=stale_decision_to_do(field_id, row["plan_id"], row["since"], tz),
        )
    before = await conn.fetchrow(
        _STATED_BEFORE_SQL,
        field_id,
        row["ended"],
        tz,
        AUTO_CREATED_BY,
        sorted(_LEGACY_AS_APPLIED_DECISIONS),
    )
    raise AutomaticReservationRefused(
        "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED",
        to_do=unbooked_run_to_do(
            field_id, row["plan_id"], row["ended"], tz, closed=row["closed"], before=before
        ),
    )


async def _reserve_for_execute(
    dispatch_authorization_id: str, request: dict[str, Any], *, user: Any
) -> HeldReservation | list[str]:
    import asyncpg

    from api.decision_service_client import get_execution_plan_state
    from api.platform_runtime import tenant_connection

    tenant_id = str(user.tenant_id) if user.tenant_id else None
    try:
        plan = await get_execution_plan_state(request["execution_plan_id"], tenant_id=tenant_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # The answer a caller who may not see the plan gets, so a missing one tells them nothing.
        raise HTTPException(404, {"detail": "dispatch authorization not found"}) from exc
    required = {"field_id", "constraints", "decided_at", "decision_id", "dispatch_authorization_id"}
    if not required | {"execution_request"} <= set(plan):
        # An older decision-service: it cannot say which decision, field and depth, or when.
        raise AutomaticReservationRefused("AQUIFER_PLAN_STATE_INCOMPLETE", 503)
    if plan["dispatch_authorization_id"] != dispatch_authorization_id:
        raise AutomaticReservationRefused("execution_plan_id_mismatch")
    if plan["decision_id"] != request["decision_id"]:
        # Rights are asked for the decision the caller names. The owner refuses this too, but only
        # after the water of the plan's field was held, or a refusal had named what holds it.
        raise AutomaticReservationRefused("decision_id_mismatch")
    if plan["execution_request"]:
        return []  # The command already exists: this call can only replay or be refused.
    # The tenant and plan were checked by get_execution_plan_state, the authorization and
    # decision above. A stop repeating a place on that plan needs no water or database lock.
    if request.get("target_type") == "task" and not reservation_applies(
        request, plan_zones=plan.get("target_zone_ids")
    ):
        return []

    async def hold() -> HeldReservation | list[str]:
        async with tenant_connection(user) as conn:
            return await _hold_water(
                conn,
                tenant_id=str(tenant_id),
                dispatch_authorization_id=dispatch_authorization_id,
                request=request,
                plan=plan,
                now=datetime.now(UTC),
            )

    try:
        try:
            return await hold()
        except FieldWaterAlreadyHeld as held:
            # Held for a command that was refused before it was sent? Then try once more.
            try:
                state = await get_execution_plan_state(held.plan_id, tenant_id=tenant_id)
            except HTTPException:
                raise held from None
            if not await return_unsent_water(
                user, authorization_id=held.authorization_id, plan_id=held.plan_id, state=state
            ):
                raise
            return await hold()
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        logger.exception("automatic irrigation reservation unavailable")
        raise AutomaticReservationRefused("AQUIFER_RESERVATION_UNAVAILABLE", 503) from exc


# ── a sealed run (ADR-0060) ─────────────────────────────────────────────────────────────────
async def effective_rain_since(
    conn: Any, *, tenant_id: str, field_id: str, decided_at: Any
) -> bool:
    """Whether it rained on the field, enough to count, since the decision was made."""
    from api.water_ledger_compute import last_entry_day

    return await conn.fetchval(
        _EFFECTIVE_RAIN_SINCE_SQL,
        UUID(tenant_id),
        field_id,
        _instant(decided_at) - _PLAN_CLOCK_SKEW,  # decision-service's clock
        automatic_run.EFFECTIVE_RAIN_ET0_SHARE,
        last_entry_day(),
    )


async def field_water_changed_since(
    conn: Any,
    *,
    tenant_id: str,
    field_id: str,
    since: Any,
    own_plan_id: str | None = None,
    device_id: str = "",
) -> str | None:
    """The name of what was done to the field's water, or stated about it, since ``since``."""
    from api.irrigation_closed_loop_runtime import _NEVER_SENT_STATUSES, OPEN_COMMANDS
    from api.water_ledger_auto import AUTO_CREATED_BY

    return await conn.fetchval(
        _FIELD_WATER_SINCE_SQL,
        UUID(tenant_id),
        field_id,
        _instant(since) - _PLAN_CLOCK_SKEW,  # decision-service's clock
        own_plan_id,
        sorted(OPEN_COMMANDS),
        device_id,
        list(_NEVER_RAN_DELIVERY_STATES),
        _NEVER_SENT_STATUSES,
        AUTO_CREATED_BY,
    )


async def refuse_changed_field_water(
    conn: Any,
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    plan: dict[str, Any],
    device_id: str,
    now: datetime,
) -> None:
    """Before every opening of a sealed run: is its dose still the answer to the field's deficit?

    Asked for every field, with or without a well. The run's own openings are part of the dose.
    Raises ``AutomaticReservationRefused`` with the name of what the decision could not have known.
    """
    await _refuse_a_second_dose(
        conn,
        tenant_id=tenant_id,
        dispatch_authorization_id=dispatch_authorization_id,
        field_id=plan["field_id"],
        decided_at=plan.get("decided_at"),
        now=now,
        own_plan_id=plan["execution_plan_id"],
    )
    since = await field_water_changed_since(
        conn,
        tenant_id=tenant_id,
        field_id=plan["field_id"],
        since=plan["decided_at"],
        own_plan_id=plan["execution_plan_id"],
        device_id=device_id,
    )
    if since:
        raise AutomaticReservationRefused(since)
    if await effective_rain_since(
        conn, tenant_id=tenant_id, field_id=plan["field_id"], decided_at=plan["decided_at"]
    ):
        raise AutomaticReservationRefused(automatic_run.RAINED_SINCE)


async def _begin_run(
    dispatch_authorization_id: str, request: dict[str, Any], *, user: Any
) -> dict[str, Any]:
    """The request a person starts a sealed run with: always its first opening, numbered here."""
    from api.decision_service_client import get_execution_plan_state
    from api.platform_runtime import tenant_connection

    layers = _command_layers(request["command_payload"])
    key = automatic_run.OPENING_KEY
    if any(type(layer.get(key, 1)) is not int or layer.get(key, 1) != 1 for layer in layers):
        raise HTTPException(409, "automatic_run_starts_with_its_first_opening")
    command = request["command_payload"]
    inner = command.get("payload") if isinstance(command.get("payload"), dict) else {}
    request = {**request, "command_payload": {**command, "payload": {**inner, key: 1}}}
    tenant_id = str(user.tenant_id)
    plan = await get_execution_plan_state(request["execution_plan_id"], tenant_id=tenant_id)
    if plan.get("automatic_run") or plan.get("dispatch_authorization_id") != (
        dispatch_authorization_id
    ):
        return request  # started already (a replay), or not this plan's: the owner answers
    async with tenant_connection(user) as conn:
        await refuse_changed_field_water(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=dispatch_authorization_id,
            plan=plan,
            device_id=str(request["target_id"]),
            now=datetime.now(UTC),
        )
    return request


async def ask_for_next_opening(
    request: dict[str, Any], *, run: dict[str, Any], plan: dict[str, Any], user: Any, now: datetime
) -> dict[str, Any]:
    """A later opening of a live run, once its dose still stands and its water is still held."""
    from api.decision_service_client import create_execution_request
    from api.platform_runtime import tenant_connection

    tenant_id, authorization = str(user.tenant_id), run["dispatch_authorization_id"]
    async with tenant_connection(user) as conn:
        await refuse_changed_field_water(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=authorization,
            plan=plan,
            device_id=run["actuator_device_id"],
            now=now,
        )
        # The first opening reserved the whole run. Released or settled since, it covers no other.
        groups = await _groups(conn, tenant_id, authorization)
        current = _current_group(groups)
        if groups and (current is None or current[1]["state"] != "reserved"):
            raise AutomaticReservationRefused("run_water_no_longer_held")
    return await create_execution_request(
        authorization, request, tenant_id=tenant_id, requested_by=user.user_id
    )


async def ask_to_close_a_run(
    request: dict[str, Any], *, run: dict[str, Any], user: Any
) -> dict[str, Any]:
    """The runner's CLOSE. It reserves nothing, so it may not carry a command that opens."""
    from api.decision_service_client import create_execution_request

    if may_open_water(request["command_payload"]):
        raise ValueError("a run is closed with a command that cannot open water")
    return await create_execution_request(
        run["dispatch_authorization_id"],
        request,
        tenant_id=str(user.tenant_id),
        requested_by=user.user_id,
    )


# ── after the owner answered ────────────────────────────────────────────────────────────────
def refusal_reason(detail: Any) -> str:
    while isinstance(detail, dict):
        detail = detail.get("detail") or detail.get("reason")
    return str(detail or "")


async def _cancel_group(
    conn: Any, *, tenant_id: str, dispatch_authorization_id: str, reason: str
) -> list[str]:
    """Release the authorization's water if it is still only ``reserved``. Idempotent."""
    from api.irrigation_reservation_lifecycle import transition

    current = _current_group(await _groups(conn, tenant_id, dispatch_authorization_id))
    if current is None or current[1]["state"] != "reserved":
        return []
    released = []
    for row in current[0]:
        if row["state"] == "reserved":
            await transition(
                conn,
                tenant_id=UUID(tenant_id),
                reservation_id=row["reservation_id"],
                target_state="cancelled",
                reason=reason[:200],
                correlation_id=_authorization_correlation(tenant_id, dispatch_authorization_id),
            )
            released.append(str(row["reservation_id"]))
    return released


async def _after_refusal(held: HeldReservation, exc: HTTPException, *, user: Any) -> None:
    """Release the water of a definitely refused execute; keep it whenever a command may exist.

    The refused attempt created nothing, but another attempt may rely on the same reservation
    (a concurrent execute, or one whose answer was lost). It is released only when every
    attempt was refused, or when the window has closed and the owner holds no request: the owner
    refuses any request after the window, so none can appear later.
    """
    from api.decision_service_client import get_execution_plan_state
    from api.platform_runtime import tenant_connection

    reason = refusal_reason(exc.detail)
    if not 400 <= exc.status_code < 500 or exc.status_code in _INCONCLUSIVE_CLIENT_CODES:
        return
    if reason == _REQUEST_EXISTS_REASON:
        return
    tenant_id, authorization = held.tenant_id, held.dispatch_authorization_id
    release_reason = f"dispatch_refused:{reason or exc.status_code}"
    async with tenant_connection(user) as conn:
        await _lock_authorization(conn, tenant_id, authorization)
        current = _current_group(await _groups(conn, tenant_id, authorization))
        if current is None or current[1]["state"] != "reserved":
            return
        reservation_id = current[1]["reservation_id"]
        await _record_event(
            conn,
            held,
            reservation_id,
            causation_id=uuid5(held.attempt_id, "refused"),
            payload={"attempt_state": "refused", "reason": reason or str(exc.status_code)},
        )
        unresolved = await conn.fetchval(_UNRESOLVED_ATTEMPTS_SQL, UUID(tenant_id), reservation_id)
        if not unresolved:
            await _cancel_group(
                conn,
                tenant_id=tenant_id,
                dispatch_authorization_id=authorization,
                reason=release_reason,
            )
            return
    if datetime.now(UTC) <= held.window_ends_at + _PLAN_CLOCK_SKEW:
        return
    plan = await get_execution_plan_state(held.execution_plan_id, tenant_id=tenant_id)
    if plan.get("dispatch_authorization_id") != authorization or plan.get("execution_request"):
        return
    async with tenant_connection(user) as conn:
        await _lock_authorization(conn, tenant_id, authorization)
        await _cancel_group(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=authorization,
            reason="window_closed_without_execution_request",
        )


async def execute_dispatch_authorization(
    dispatch_authorization_id: str, request: dict[str, Any], *, user: Any
) -> dict[str, Any]:
    """Ask decision-service for the execution request, holding the well's water when it needs it.

    With the flags off, or for a CLOSE/stop, this is the owner call and nothing else. The
    reservation is committed before the call and no connection is held while it runs. A sealed run
    starts here, with its first opening; ``run_live_automatic_runs`` asks for the later ones. A
    proposal of the daily bridge is first compared with the ledger row it was read from.
    """
    from api.decision_service_client import create_execution_request
    from api.water_decision_bridge import checked_ledger_version, refused_meanwhile

    vouched = await checked_ledger_version(dispatch_authorization_id, request, user=user)
    held, flags = None, []
    if (
        automatic_run.automatic_runner_enabled()
        and str(request.get("operation_type") or "").strip().lower() == automatic_run.OPERATION
        and may_open_water(request.get("command_payload"))
    ):
        import asyncpg

        try:
            request = await _begin_run(dispatch_authorization_id, request, user=user)
        except AutomaticReservationRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
            logger.exception("the field's water could not be read before a sealed run")
            raise HTTPException(503, "field_water_unavailable") from exc
        except HTTPException as exc:
            if exc.status_code in _ENGINE_DOWN_CODES:
                raise HTTPException(503, "decision-service execution unavailable") from exc
            raise
    if automatic_reservation_enabled() and reservation_applies(request):
        try:
            answer = await _reserve_for_execute(dispatch_authorization_id, request, user=user)
        except AutomaticReservationRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except HTTPException as exc:
            if exc.status_code in _ENGINE_DOWN_CODES:
                raise HTTPException(
                    status_code=503, detail="decision-service execution unavailable"
                ) from exc
            raise
        held, flags = (answer, []) if isinstance(answer, HeldReservation) else (None, answer)
    try:
        result = await create_execution_request(
            dispatch_authorization_id,
            request,
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            requested_by=user.user_id,
            **({"ledger_version": vouched} if vouched else {}),
        )
    except HTTPException as exc:
        if held is not None:
            try:
                await _after_refusal(held, exc, user=user)
            except Exception:  # noqa: BLE001 — the water stays held; the owner's answer stands
                logger.exception("automatic irrigation reservation kept after a refused dispatch")
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service execution unavailable"
            ) from exc
        raise refused_meanwhile(exc)  # noqa: B904 — the owner's own answer, in words
    if held is not None:
        return {**result, "water_reservation": held.evidence}
    if flags:
        return {**result, "water_reservation": {"reservation_held": False, "flags": flags}}
    return result


def request_state(result: Any) -> str:
    """The state an authoritative answer of the execute call may carry.

    A new request is ``queued``. A replay is the same stored request wherever it has got to: once
    the actuator took it, it is no longer ``queued``, and refusing that answer (503) would leave a
    caller whose first answer was lost unable to learn that the command already exists.
    """
    answer = result if isinstance(result, dict) else {}
    state = answer.get("execution_state")
    replayed = answer.get("replay") is True and state in ("delivering", "accepted", "failed")
    return state if replayed else "queued"


# ── proven never to have run ────────────────────────────────────────────────────────────────
async def release_proven_never_ran(
    conn: Any, *, tenant_id: str, dispatch_authorization_id: str | None = None
) -> list[str]:
    """Release the tenant's automatic reservations whose command provably never opened a valve.

    Proof is the actuator's own record: the plan's only dispatched OPEN ended ``simulated``,
    ``device_rejected`` (a signed device answer), or ``publish_failed`` with the reason
    ``not_handed_to_broker``. No row, ``publish_failed`` without that reason (an older actuator),
    ``expired`` and every other state prove nothing and keep the water held. Runs before a new reservation, so
    unused water is never the reason another field is refused. With an authorization it looks at
    that one only: a caller that already holds one authorization's rows must not wait for others.
    """
    from api.irrigation_closed_loop_runtime import OPEN_COMMANDS

    released: list[str] = []
    for row in await conn.fetch(
        _NEVER_RAN_SQL,
        UUID(tenant_id),
        sorted(OPEN_COMMANDS),
        list(_NEVER_RAN_DELIVERY_STATES),
        dispatch_authorization_id,
    ):
        released += await _cancel_group(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=row["execution_ref_id"],
            reason="command_never_ran",
        )
    return released


def proof_nothing_was_sent(
    state: dict[str, Any], *, authorization_id: str, now: datetime
) -> str | None:
    """Pure: why no OPEN of this authorization was or will ever be sent, by the owner's record.

    ``None`` proves nothing, and an owner that does not say (an older one) proves nothing either.
    decision-service creates no request and hands none over once the plan's window has closed, and
    a receipt is final. Which refusals sent nothing is the actuator's own closed list
    (``NOTHING_SENT_REASONS`` in its ``command_delivery.py``), sent as ``nothing_sent``.
    """
    if state.get("dispatch_authorization_id") != authorization_id:
        return None
    if "execution_request" not in state:
        return None
    ends = _instant(state.get("planned_end"))
    closed = ends is not None and now > ends + _PLAN_CLOCK_SKEW
    request = state["execution_request"]
    if not request:
        return "window_closed_without_execution_request" if closed else None
    if request.get("state") == "queued":
        return "window_closed_before_dispatch" if closed else None
    receipt = request.get("receipt") or {}
    age = receipt.get("age_s")
    if (
        request.get("state") == receipt.get("status") == "failed"
        and receipt.get("nothing_sent") is True
        and isinstance(age, int | float)
        and age >= _RECEIPT_SETTLED_SECONDS
    ):
        return f"command_refused_unsent:{receipt.get('reason')}"
    return None


async def return_unsent_water(
    user: Any,
    *,
    authorization_id: str,
    plan_id: str,
    state: dict[str, Any],
    now: datetime | None = None,
) -> list[str]:
    """Release the water of a command that provably was never sent; the released reservations.

    The refusal speaks for one attempt of the actuator. An earlier one that did send left its row,
    which is committed before the broker is given the OPEN, so any row of this plan keeps the water.
    """
    from api.irrigation_closed_loop_runtime import OPEN_COMMANDS
    from api.platform_runtime import tenant_connection

    reason = proof_nothing_was_sent(
        state, authorization_id=authorization_id, now=now or datetime.now(UTC)
    )
    if reason is None:
        return []
    tenant_id = str(user.tenant_id)
    request_id = (state["execution_request"] or {}).get("execution_request_id")
    async with tenant_connection(user) as conn:
        await _lock_authorization(conn, tenant_id, authorization_id)
        if await conn.fetchval(
            _OPENING_ON_RECORD_SQL, UUID(tenant_id), plan_id, request_id, sorted(OPEN_COMMANDS)
        ):
            return []
        released = await _cancel_group(
            conn, tenant_id=tenant_id, dispatch_authorization_id=authorization_id, reason=reason
        )
    if released:
        logger.info("automatic irrigation water returned, %s: %s", reason, released)
    return released


# ── settlement: called right after the as-applied row is written ────────────────────────────
async def _settle(
    conn: Any,
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    field_id: str,
    season_id: str | None,
    planned_start: datetime,
    planned_end: datetime,
    opened: bool,
    reconciliation: dict[str, Any],
    quality: str | None,
    statement: Any = None,
) -> dict[str, Any] | None:
    from api.canonical_well_capability import AQUIFER_ALLOCATION_UNVERIFIED
    from api.irrigation_reservation_lifecycle import transition
    from api.irrigation_source_binding import aquifer_allocation_blocker

    if not await _reservations_possible(conn):
        return None
    applied = reconciliation.get("applied_volume_m3")
    truth = reconciliation.get("truth") or {}
    # "blocked": the as-applied record refuses the figure (ADR-0049's named holds), whatever it is.
    refused = reconciliation.get("status") == "blocked"
    measured = quality in LEDGER_ELIGIBLE_VOLUME_QUALITIES
    volume = Decimal(str(applied)) if measured and not refused and applied is not None else None
    ran = (_instant(truth.get("actual_start_at")), _instant(truth.get("actual_end_at")))
    correlation = _authorization_correlation(tenant_id, dispatch_authorization_id)
    await _lock_authorization(conn, tenant_id, dispatch_authorization_id)
    groups = await _groups(conn, tenant_id, dispatch_authorization_id)
    current = _current_group(groups)
    if current is None:
        if not opened:
            return None
        if not groups:
            # No reservation was ever made: only a well field's use is an exception.
            if not automatic_reservation_enabled():
                return None
            blocker = await aquifer_allocation_blocker(
                conn,
                field_id,
                tenant_id=tenant_id,
                season_id=season_id,
                start=ran[0] or planned_start,
                end=ran[1] or planned_end,
            )
            if blocker != AQUIFER_ALLOCATION_UNVERIFIED:
                return None
        outcome = {
            "status": "use_unbooked_no_live_reservation",
            "volume_m3": None if volume is None else str(volume),
            "quality": quality,
            "reservation_held": False,
            "flags": ["AQUIFER_USE_WITHOUT_LIVE_RESERVATION"],
        }
        if not groups:
            # The record this transaction just wrote is what counts against the share
            # (``_UNRESERVED_USE_SQL``). The lock makes a reservation deciding now wait for it.
            use = await conn.fetch(
                _UNRESERVED_USE_SQL, UUID(tenant_id), dispatch_authorization_id, None, None, None
            )
            outcome["counted_on_aquifers"] = {row["aquifer_id"]: str(row["m3"]) for row in use}
            for row in use:
                await _lock_aquifer(conn, tenant_id, row["aquifer_id"])
        cancelled = [charged for rows in groups if (charged := _charged(rows)) is not None]
        if cancelled:
            # Its reservation is gone but the water was drawn: it still counts on the aquifer.
            charged = cancelled[-1]
            others, at = await _drawn_elsewhere(conn, tenant_id, charged, field_id, ran)
            for aquifer in [charged["shared_resource_id"]] if others is None else others:
                await _record_use(
                    conn, tenant_id, charged, correlation, outcome, volume, aquifer=aquifer, at=at
                )
        return outcome
    rows, charged = current
    reserved = reserved_m3(charged)
    base = {
        "aquifer_reservation_id": str(charged["reservation_id"]),
        "evaluation_id": str(charged["evaluation_id"]),
        "shared_resource_id": charged["shared_resource_id"],
        "reserved_m3": str(reserved),
        "quality": quality,
    }
    if charged["aquifer_settled_proven_m3"] is not None:
        return {
            **base,
            "status": "replayed",
            "proven_m3": str(charged["aquifer_settled_proven_m3"]),
            "budget_id": str(charged["aquifer_settled_budget_id"]),
        }
    if charged["state"] == "reserved":
        if not opened:
            released = await release_proven_never_ran(
                conn, tenant_id=tenant_id, dispatch_authorization_id=dispatch_authorization_id
            )
            status = "released_never_ran" if released else "held_start_not_confirmed"
            flags = [] if released else ["AQUIFER_SETTLEMENT_REQUIRED"]
            return {**base, "status": status, "reservation_held": not released, "flags": flags}
        # The device confirmed the OPEN, however late it is known: past the window the charged
        # row is still held (budgeted rows never expire) and its use is still real. Path members
        # that charged nothing may have expired with the window and are left as they are.
        for row in rows:
            if row["state"] == "reserved":
                await transition(
                    conn,
                    tenant_id=UUID(tenant_id),
                    reservation_id=row["reservation_id"],
                    target_state="active",
                    reason="automatic_irrigation_started",
                    correlation_id=correlation,
                )
        rows, charged = _current_group(await _groups(conn, tenant_id, dispatch_authorization_id))
    others, at = await _drawn_elsewhere(conn, tenant_id, charged, field_id, ran)
    if others is not None:
        # The water did not come (only) from the well it was reserved on: nothing is booked to
        # that aquifer, and what was measured counts against the one the field draws on.
        outcome = {
            **base,
            "status": "held_source_changed",
            "measured_m3": None if volume is None else str(volume),
            "drawn_from_aquifers": others,
            "reservation_held": True,
            "flags": ["AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION", "AQUIFER_SETTLEMENT_REQUIRED"],
        }
        for aquifer in others or [None]:
            await _record_use(
                conn,
                tenant_id,
                charged,
                correlation,
                outcome,
                volume,
                aquifer=aquifer,
                at=at,
                statement=statement,
            )
        return outcome
    if volume is None and measured and truth.get("actual_volume_m3") is not None:
        return {
            **base,
            "status": "held_measurement_refused",
            "refused_m3": str(truth["actual_volume_m3"]),
            "refused_reasons": truth.get("blocking_reasons") or [reconciliation.get("reason")],
            "reservation_held": True,
            "flags": ["AQUIFER_MEASUREMENT_REFUSED", "AQUIFER_SETTLEMENT_REQUIRED"],
        }
    if volume is None:
        return {
            **base,
            "status": "provisional_unconfirmed",
            "estimated_m3": reconciliation.get("provisional_volume_m3"),
            "reservation_held": True,
            "flags": [],
        }
    if volume == 0 and quality != "measured_meter":
        # The valve opened. Only a totalizer proves that nothing flowed; flow samples of zero may
        # be the gaps. (A still meter beside a measured flow is refused before it gets here.)
        return {
            **base,
            "status": "zero_use_not_proven",
            "reservation_held": True,
            "flags": ["AQUIFER_ZERO_USE_NOT_PROVEN", "AQUIFER_SETTLEMENT_REQUIRED"],
        }
    flags = ["AUTOMATIC_USE_EXCEEDED_RESERVATION"] if volume > reserved else []
    if ran[1] is not None and ran[1] > charged["ends_at"]:
        flags.append("AQUIFER_USE_OUTSIDE_RESERVED_WINDOW")
    settled = await settle_measured_use(
        conn,
        tenant_id=tenant_id,
        rows=rows,
        charged=charged,
        volume=volume,
        flags=flags,
        correlation_id=correlation,
        release_reason="automatic_irrigation_settled",
        refusal=AutomaticReservationRefused,
    )
    if settled["flags"]:
        # An overrun is booked in full or, above the share, refused by v170 and still held.
        await _record_use(
            conn,
            tenant_id,
            charged,
            correlation,
            settled,
            volume,
            aquifer=charged["shared_resource_id"],
            at=charged["starts_at"],
            statement=statement,
        )
    return {**base, **settled}


async def _drawn_elsewhere(
    conn: Any,
    tenant_id: str,
    charged: Any,
    field_id: str,
    ran: tuple[datetime | None, datetime | None],
) -> tuple[list[str | None] | None, datetime]:
    """``None`` when the run drew on the charged well alone, else the other aquifers (sorted;
    ``None`` in the list is a well without a budget), and the instant its use belongs to."""
    start = ran[0] or charged["starts_at"]
    end = ran[1] or max(start, charged["ends_at"])
    wells = await _field_wells(conn, tenant_id, charged, field_id, start=start, end=end)
    if [well["charged"] for well in wells] == [True]:
        return None, charged["starts_at"]
    return [well["aquifer_id"] for well in wells if not well["charged"]], start


async def _lock_aquifer(conn: Any, tenant_id: str, aquifer: str) -> None:
    """A reservation deciding on this aquifer sees the use this transaction records, or waits."""
    from api.irrigation_reservation_adapter import ADVISORY_XACT_LOCK_SQL
    from api.irrigation_source_binding import aquifer_lock_key

    await conn.execute(ADVISORY_XACT_LOCK_SQL, aquifer_lock_key(tenant_id, aquifer))


async def _record_use(
    conn: Any,
    tenant_id: str,
    charged: Any,
    correlation: UUID,
    outcome: dict[str, Any],
    volume: Decimal | None,
    *,
    aquifer: str | None,
    at: datetime,
    status: str | None = None,
    statement: Any = None,
) -> None:
    """Put a flagged use on the reservation's own append-only log, once.

    The one place where automatic use that no budget row holds is recorded: ``aquifer_id`` names
    the aquifer it came from (``null``: unknown, or not to be counted), ``counts_at`` its period.
    A run nothing measured yet counts as the volume reserved for it until a measurement replaces it.
    ``statement``: the event of the person's statement the figure comes from.
    """
    if aquifer is not None:
        await _lock_aquifer(conn, tenant_id, aquifer)
    status = status or outcome["status"]
    reserved = str(reserved_m3(charged))
    used = {"estimated_m3": reserved} if volume is None else {"measured_m3": str(volume)}
    await conn.execute(
        _RECORD_EVENT_SQL,
        UUID(tenant_id),
        charged["reservation_id"],
        "activated",
        uuid5(
            correlation,
            ":".join(map(str, filter(None, (f"{status}:{volume}:{aquifer}", statement)))),
        ),
        correlation,
        json.dumps(
            {
                **used,
                "reserved_m3": reserved,
                "settlement": status,
                "aquifer_id": aquifer,
                "counts_at": at.isoformat(),
                "flags": outcome["flags"],
                **({"statement": str(statement)} if statement else {}),
            }
        ),
    )


async def unbooked_automatic_use_m3(
    conn: Any,
    *,
    tenant_id: str,
    shared_resource_id: str,
    period_start: datetime,
    period_end: datetime,
) -> Decimal:
    """Automatic use of an aquifer that neither its budget nor a live reservation counts.

    Subtract it from the share beside ``daily_used_m3`` and the outstanding reservations. For each
    recorded use (``_record_use``) it is what exceeds the amount already counted: the settled
    volume, or the reserved volume while held, or nothing (cancelled, or another aquifer's
    reservation). A later settlement of that use takes it back to zero by itself.

    While the flag is on, a run that opened with no reservation at all counts too, from its own
    as-applied record: once per aquifer, in the period it opened in.
    """
    tenant = UUID(str(tenant_id))
    unbooked = await conn.fetchval(
        _UNBOOKED_USE_SQL, tenant, shared_resource_id, period_start, period_end
    )
    if automatic_reservation_enabled() and await conn.fetchval(_SCHEMA_READY_SQL):
        for run in await conn.fetch(
            _UNRESERVED_USE_SQL, tenant, None, shared_resource_id, period_start, period_end
        ):
            unbooked += run["m3"]
    return unbooked


async def _refuse_correction(
    conn: Any, *, plan: Any, outcome: dict[str, Any], late: dict[str, Any] | None
) -> dict[str, Any]:
    """Name what a better reading says about water already settled, and that it changes nothing.

    v298 (``guard_aquifer_reservation_settlement``) refuses any second write of a settlement, so
    neither a correction nor a top-up exists: the budget keeps the settled figure, and the later
    one and their difference are recorded beside the reservation and returned.
    """
    later = (late or {}).get("later_volume_m3")
    if later is None or outcome.get("proven_m3") is None:
        return outcome
    later, settled = Decimal(str(later)), Decimal(outcome["proven_m3"])
    if later == settled or (late.get("at_least") and later < settled):
        return outcome
    flags = [*outcome.get("flags", []), "AQUIFER_SETTLEMENT_CORRECTION_REFUSED"]
    refused = late.get("later_refused") or []
    if (
        not refused
        and later > Decimal(outcome["reserved_m3"])
        and "AUTOMATIC_USE_EXCEEDED_RESERVATION" not in flags
    ):
        flags.append("AUTOMATIC_USE_EXCEEDED_RESERVATION")
    outcome = {
        **outcome,
        "flags": flags,
        "correction": {
            "status": "refused",
            "reason": "AQUIFER_SETTLEMENT_WRITTEN_ONCE",
            "settled_m3": str(settled),
            "later_m3": str(later),
            "later_quality": late.get("later_quality"),
            "difference_m3": str(later - settled),
            "later_refused": refused,
        },
    }
    tenant_id, authorization = str(plan.tenant_id), str(plan.authorization_id)
    _, charged = _current_group(await _groups(conn, tenant_id, authorization))
    await _record_use(
        conn,
        tenant_id,
        charged,
        _authorization_correlation(tenant_id, authorization),
        outcome,
        later,
        # A meter above the settled figure is real use; a weaker later estimate, or a reading the
        # as-applied record itself refuses, is not counted.
        aquifer=charged["shared_resource_id"]
        if late.get("later_quality") == "measured_meter" and not refused
        else None,
        at=charged["starts_at"],
        status="correction_refused",
    )
    return outcome


async def settle_automatic_irrigation(
    conn: Any,
    *,
    plan: Any,
    opened: bool,
    reconciliation: dict[str, Any],
    volume_quality: str | None,
    late_evidence: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """What the as-applied record just written does to the dispatch's water reservation.

    ``None`` when the dispatch holds none and needs none. Reservations made while the flag was
    on are settled whatever the flag says now: turning it off never hides real use. Runs in a
    savepoint; a settlement fault never loses the as-applied evidence — it is returned, the
    reservation stays counted, and the sweep tries again while a booked run still holds water.
    One figure settles: the one the water ledger booked (``late_evidence`` never replaces it).
    """
    import asyncpg

    try:
        async with conn.transaction():
            outcome = await _settle(
                conn,
                tenant_id=str(plan.tenant_id),
                dispatch_authorization_id=str(plan.authorization_id),
                field_id=plan.field_id,
                season_id=plan.season_id,
                planned_start=_instant(plan.planned_start_at),
                planned_end=_instant(plan.planned_end_at),
                opened=opened,
                reconciliation=reconciliation,
                quality=volume_quality,
            )
            if outcome is not None:
                if late_evidence is None and outcome["status"] == "replayed":
                    late_evidence = await _measured_after_a_statement(
                        conn, str(plan.tenant_id), outcome, reconciliation, volume_quality
                    )
                outcome = await _refuse_correction(
                    conn, plan=plan, outcome=outcome, late=late_evidence
                )
                held_id = outcome.get("aquifer_reservation_id")
                if held_id and await conn.fetchval(
                    _APPROVAL_FLAG_SQL,
                    UUID(str(plan.tenant_id)),
                    UUID(held_id),
                    _APPROVAL_NOT_STANDING,
                ):
                    outcome["flags"] = [*outcome.get("flags", []), _APPROVAL_NOT_STANDING]
    except (AutomaticReservationRefused, ValueError, asyncpg.PostgresError) as exc:
        reason = getattr(exc, "sqlstate", None) or str(exc)
        outcome = {
            "status": "settlement_refused",
            "reason": reason,
            "reservation_held": True,
            "flags": ["AQUIFER_SETTLEMENT_REQUIRED"],
        }
    return outcome


# ── settled by a person (ADR-0058, §12) ─────────────────────────────────────────────────────
_STATED = "stated_by_person"
_PLANS_WATER_SQL = """
SELECT DISTINCT r.execution_ref_id AS authorization_id, e.payload ->> 'field_id' AS field_id
  FROM irrigation_resource_reservations r
  JOIN irrigation_resource_reservation_events e
    ON e.tenant_id = r.tenant_id AND e.reservation_id = r.reservation_id
   AND e.event_type = 'reserved' AND e.payload ->> 'attempt_state' = 'requested'
 WHERE r.tenant_id = $1 AND r.execution_ref_type = 'execution_request'
   AND e.payload ->> 'execution_plan_id' = $2
"""
_LAST_STATEMENT_SQL = f"""
SELECT e.event_id, e.payload FROM irrigation_resource_reservation_events e
 WHERE e.tenant_id = $1 AND e.reservation_id = $2 AND e.event_type = 'reserved'
   AND e.payload ->> 'attempt_state' = '{_STATED}'
 ORDER BY e.occurred_at DESC LIMIT 1
"""
# Why "it never opened" cannot be true of this plan, or null. The actuator records a signed answer that
# came after its deadline as 'ack_after_expiry' and settles nothing by it: the command was received.
# A meter counts as in ADR-0049: bound to the very device that was told to open, and with the same
# allowance ($10) around the window. Two readings in a row tell of the water between them, so the rise
# counts when the window lies between them, wholly or in part.
_OPENED_ON_RECORD_SQL = """
WITH l AS MATERIALIZED (
  SELECT x.device_id, x.delivery_state, x.delivery_reason FROM device_commands_log x
   WHERE x.tenant_id = $1 AND x.payload ->> 'execution_plan_id' = $2
     AND lower(btrim(x.command)) = ANY($4::text[]))
SELECT CASE
  WHEN EXISTS (SELECT 1 FROM (
         SELECT t.sensor_type, t.value, t.recorded_at,
                lag(t.value) OVER w AS value_before, lag(t.recorded_at) OVER w AS read_before
           FROM iot_devices d
           JOIN device_telemetry t ON t.tenant_id = d.tenant_id AND t.device_id = d.device_id
          WHERE d.field_id = $5 AND d.type = 'water_meter'
            AND d.metadata ->> 'measures_actuator' IN (SELECT l.device_id FROM l)
            AND t.recorded_at >= $6::timestamptz - $10::interval
            AND t.recorded_at <= $7::timestamptz + $10::interval
         WINDOW w AS (PARTITION BY t.device_id, t.sensor_type ORDER BY t.recorded_at, t.value)) m
        WHERE (m.sensor_type = $8 AND m.value <> m.value_before
               AND m.recorded_at > $6 AND m.read_before < $7)
           OR (m.sensor_type = $9 AND m.value > 0 AND m.recorded_at BETWEEN $6 AND $7))
       THEN 'METER_RAN_IN_THE_RESERVED_WINDOW'
  WHEN EXISTS (SELECT 1 FROM l WHERE l.delivery_state = 'device_acked')
    OR EXISTS (SELECT 1 FROM as_applied_irrigation_runs r
                 JOIN as_applied_irrigation_receipts c
                   ON c.tenant_id = r.tenant_id AND c.run_id = r.id AND c.state = 'running'
                WHERE r.tenant_id = $1 AND r.authorization_id = $3)
       THEN 'DEVICE_CONFIRMED_THE_OPENING'
  WHEN EXISTS (SELECT 1 FROM l WHERE l.delivery_reason = 'ack_after_expiry')
       THEN 'DEVICE_ANSWERED_AFTER_THE_DEADLINE' END
"""


async def _measured_after_a_statement(
    conn: Any, tenant_id: str, outcome: dict[str, Any], measured: dict[str, Any], quality: Any
) -> dict[str, Any] | None:
    """The first figure of a run a person settled before: later evidence, never a correction."""
    volume = measured.get("applied_volume_m3")
    if (
        volume is None
        or measured.get("status") == "blocked"
        or quality not in LEDGER_ELIGIBLE_VOLUME_QUALITIES
    ):
        return None
    held_id = UUID(outcome["aquifer_reservation_id"])
    if not await conn.fetchrow(_LAST_STATEMENT_SQL, UUID(tenant_id), held_id):
        return None
    return {"later_volume_m3": str(volume), "later_quality": quality, "later_refused": []}


async def _last_statement(
    conn: Any, tenant_id: str, reservation_id: Any
) -> tuple[Any, dict[str, Any]]:
    row = await conn.fetchrow(_LAST_STATEMENT_SQL, UUID(tenant_id), reservation_id)
    if row is None:
        return None, {}
    said = row["payload"]
    return row["event_id"], json.loads(said) if isinstance(said, str) else said


async def settle_by_statement(user: Any, said: Any, *, now: datetime | None = None) -> dict:
    """Settle the water of an opening whose end no record tells, with what a person found out.

    The last resort of ``_WATER_STILL_HELD_SQL``: only once the window is over, by a holder of the
    irrigation specialty, and never against a record. It is written once and with its author;
    what a device or a meter says later is kept beside it and counted (``_settle``).
    """
    import asyncpg

    from api.platform_runtime import tenant_connection

    try:
        async with tenant_connection(user) as conn, conn.transaction():
            return await _settle_as_stated(conn, user, said, now=now or datetime.now(UTC))
    except AutomaticReservationRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except asyncpg.PostgresError as exc:
        logger.exception("held automatic irrigation water could not be settled as stated")
        raise HTTPException(503, "AQUIFER_RESERVATION_UNAVAILABLE") from exc


async def _settle_as_stated(conn: Any, user: Any, said: Any, *, now: datetime) -> dict[str, Any]:
    from core.authorization import Permission, has_permission

    from api.farm_scope import refuse_ungranted_field
    from api.irrigation_closed_loop_runtime import (
        OPEN_COMMANDS,
        WATER_FLOW_RATE_SENSOR,
        WATER_METER_TOTAL_SENSOR,
        settlement_enabled,
    )
    from api.irrigation_commissioning_runtime import _require_agronomist

    if not settlement_enabled():
        # Nothing would look at what a device or a meter says after the statement.
        raise AutomaticReservationRefused("AUTOMATIC_IRRIGATION_SETTLEMENT_OFF")
    if not has_permission(user, Permission.IRRIGATION_MANAGE):
        raise HTTPException(403, {"error": "permission_denied", "need": "irrigation:manage"})
    tenant_id, plan_id = str(user.tenant_id), said.execution_plan_id
    unknown = AutomaticReservationRefused("NO_WATER_HELD_FOR_THIS_PLAN", 404)
    if not await _reservations_possible(conn):
        raise unknown
    found = await conn.fetch(_PLANS_WATER_SQL, UUID(tenant_id), plan_id)
    if len(found) != 1:
        raise unknown
    authorization, field_id = found[0]["authorization_id"], found[0]["field_id"]
    await refuse_ungranted_field(conn, user, field_id, unknown.detail)
    await _require_agronomist(conn, user)
    await _lock_authorization(conn, tenant_id, authorization)
    groups = await _groups(conn, tenant_id, authorization)
    current = _current_group(groups)
    statement = {
        "opened": said.opened,
        "used_m3": None if said.used_m3 is None else str(said.used_m3),
        "basis": said.basis,
        "note": said.note.strip(),
        "stated_by": str(user.user_id),
    }
    answer = {"execution_plan_id": plan_id, "field_id": field_id, "statement": statement}
    if current is None or current[1]["aquifer_settled_proven_m3"] is not None:
        # Settled already. The same statement again is an answer that was lost, if it is what settled
        # the water; anything else is refused.
        for charged in filter(None, map(_charged, groups)):
            _, last = await _last_statement(conn, tenant_id, charged["reservation_id"])
            if statement.items() <= last.items() and (
                charged["aquifer_settled_proven_m3"] == said.used_m3
            ):
                water = {
                    "status": "already_settled_as_stated",
                    "reservation_held": False,
                    "flags": last.get("against_record", []),
                }
                return {**answer, "replay": True, "water_reservation": water}
        raise AutomaticReservationRefused("AQUIFER_SETTLEMENT_WRITTEN_ONCE")
    charged = current[1]
    if now <= charged["ends_at"] + _PLAN_CLOCK_SKEW:
        # The command may still be handed out, or its answer may still come.
        raise AutomaticReservationRefused("RESERVED_WINDOW_NOT_OVER")
    against = []
    if not said.used_m3:  # "never opened", or that nothing flowed
        bracket = timedelta(minutes=METER_BRACKET_TOLERANCE_MINUTES)
        if now <= charged["ends_at"] + _PLAN_CLOCK_SKEW + bracket:
            # The meter's reading after the window is still to come, and it alone may contradict this.
            raise AutomaticReservationRefused("METER_BRACKET_STILL_OPEN")
        opened = await conn.fetchval(
            _OPENED_ON_RECORD_SQL,
            UUID(tenant_id),
            plan_id,
            authorization,
            sorted(OPEN_COMMANDS),
            field_id,
            charged["starts_at"],
            charged["ends_at"] + _PLAN_CLOCK_SKEW,
            WATER_METER_TOTAL_SENSOR,
            WATER_FLOW_RATE_SENSOR,
            bracket,
        )
        if opened and not said.opened:
            raise AutomaticReservationRefused(opened)
        if opened == "METER_RAN_IN_THE_RESERVED_WINDOW":
            # Nothing flowed, says a person, and the valve's own meter moved. The person was there,
            # so the well gets its water back; the field waits for a balance, and both are on record.
            against = [opened]
    correlation = _authorization_correlation(tenant_id, authorization)
    event, last = await _last_statement(conn, tenant_id, charged["reservation_id"])
    recorded = {**statement, **({"against_record": against} if against else {})}
    if not recorded.items() <= last.items():
        # Named after the one before it, so that a figure stated again after another is a new event.
        await conn.execute(
            _RECORD_EVENT_SQL,
            UUID(tenant_id),
            charged["reservation_id"],
            "reserved",
            uuid5(correlation, f"{event}:{json.dumps(recorded, sort_keys=True)}"),
            correlation,
            json.dumps(
                {
                    "attempt_state": _STATED,
                    "dispatch_authorization_id": authorization,
                    "execution_plan_id": plan_id,
                    "field_id": field_id,
                    **recorded,
                }
            ),
        )
        event, _ = await _last_statement(conn, tenant_id, charged["reservation_id"])
    if not said.opened:
        released = await _cancel_group(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=authorization,
            reason=f"never_opened_stated_by:{user.user_id}",
        )
        if not released:
            raise AutomaticReservationRefused("AQUIFER_SETTLEMENT_REQUIRED")
        water = {"status": "released_as_stated", "reservation_held": False, "flags": []}
        return {**answer, "water_reservation": water}
    reserved = reserved_m3(charged)
    if said.basis == "estimate" and said.used_m3 < reserved:
        raise AutomaticReservationRefused("ESTIMATE_BELOW_THE_RESERVED_VOLUME")
    booked = await conn.fetch(_RUN_BOOKINGS_SQL, UUID(tenant_id), authorization)
    measured = sum((max(r["m3"], r["later_m3"] or 0) for r in booked if r["booked"]), Decimal(0))
    if said.used_m3 < measured:
        raise AutomaticReservationRefused("STATED_LESS_THAN_WAS_MEASURED")
    water = await _settle(
        conn,
        tenant_id=tenant_id,
        dispatch_authorization_id=authorization,
        field_id=field_id,
        season_id=None,
        planned_start=charged["starts_at"],
        planned_end=charged["ends_at"],
        opened=True,
        reconciliation={
            "status": "reconciled",
            "applied_volume_m3": str(said.used_m3),
            "truth": {"actual_volume_m3": str(said.used_m3)},
        },
        quality="measured_meter",  # its own word for a proven volume, an empty one included
        statement=event,
    )
    water = {**water, "quality": f"{_STATED}:{said.basis}", "flags": [*water["flags"], *against]}
    return {**answer, "water_reservation": water}


# ── a sealed run of several openings: one hold, settled once (ADR-0060) ─────────────────────
def _run_measured(rows: list[Any]) -> tuple[dict[str, Any], str | None, dict[str, Any] | None]:
    """Pure: the openings on record as one reconciliation, its quality, and any later figure.

    The sum is only as good as its weakest part, and there is none while one opening is not booked.
    """
    metered = "measured_meter"
    if not rows or not all(row["booked"] for row in rows):
        unmeasured = {"status": "unmeasured", "reason": "RUN_OPENING_NOT_MEASURED"}
        known = [row for row in rows if row["booked"]]
        if not known:
            return unmeasured, None, None
        # The run used at least this. It settles nothing, but above a settled figure it is real use.
        sofar, quality, late = _run_measured(known)
        late = late or {
            "later_volume_m3": sofar["applied_volume_m3"],
            "later_quality": quality,
            "later_refused": [],
        }
        return unmeasured, None, {**late, "at_least": True}
    quality = next((row["quality"] for row in rows if row["quality"] != metered), metered)
    total = sum((row["m3"] for row in rows), Decimal(0))
    measured = {
        "status": "reconciled",
        "applied_volume_m3": str(total),
        "truth": {
            "actual_volume_m3": str(total),
            "actual_start_at": min(
                (row["started"] for row in rows if row["started"]), default=None
            ),
            "actual_end_at": max((row["ended"] for row in rows if row["ended"]), default=None),
        },
    }
    again = [row for row in rows if row["later_m3"] is not None]
    if not again:
        return measured, quality, None
    refused = [json.loads(r) if isinstance(r := row["later_refused"], str) else r for row in again]
    late = {
        "later_volume_m3": str(
            sum(
                (row["m3"] if row["later_m3"] is None else row["later_m3"] for row in rows),
                Decimal(0),
            )
        ),
        "later_quality": next(
            (row["later_quality"] for row in again if row["later_quality"] != metered), metered
        ),
        "later_refused": sorted({reason for reasons in refused for reason in reasons or []}),
    }
    return measured, quality, late


async def _settle_run(
    conn: Any, *, tenant_id: str, authorization_id: str, rows: list[Any]
) -> dict[str, Any] | None:
    """Settle the hold with what the openings of the run used together."""
    measured, quality, late = _run_measured(rows)
    return await settle_automatic_irrigation(
        conn,
        plan=SimpleNamespace(
            tenant_id=tenant_id,
            authorization_id=authorization_id,
            field_id=rows[0]["field_id"],
            season_id=rows[0]["season_id"],
            planned_start_at=rows[0]["planned_start_at"],
            planned_end_at=rows[0]["planned_end_at"],
        ),
        opened=True,
        reconciliation=measured,
        volume_quality=quality,
        late_evidence=late,
    )


async def settle_run_opening(conn: Any, *, plan: Any) -> dict[str, Any] | None:
    """What the record of one opening does to the water its run holds.

    Nothing while the hold is live: the next opening relies on it, and it is settled once, for the
    whole run (``settle_ended_run``). A hold already settled, given back, or never made is answered
    here, with what the run used so far.
    """
    import asyncpg

    tenant_id, authorization = str(plan.tenant_id), str(plan.authorization_id)
    try:
        async with conn.transaction():
            if not await _reservations_possible(conn):
                return None
            await _lock_authorization(conn, tenant_id, authorization)
            current = _current_group(await _groups(conn, tenant_id, authorization))
            if current is not None and current[1]["aquifer_settled_proven_m3"] is None:
                return {
                    "status": "held_run_in_progress",
                    "aquifer_reservation_id": str(current[1]["reservation_id"]),
                    "reservation_held": True,
                    "flags": [],
                }
            rows = await conn.fetch(_RUN_BOOKINGS_SQL, UUID(tenant_id), authorization)
            return await _settle_run(
                conn, tenant_id=tenant_id, authorization_id=authorization, rows=rows
            )
    except asyncpg.PostgresError as exc:
        return {
            "status": "settlement_refused",
            "reason": exc.sqlstate,
            "reservation_held": True,
            "flags": ["AQUIFER_SETTLEMENT_REQUIRED"],
        }


NEVER_OPENED, OPENING_BOOKED = "never_opened", "booked"
WAITS_FOR_DEVICE = "OPENING_WAITS_FOR_THE_DEVICE"


def run_openings(
    requested: list[dict[str, Any]],
    commands: list[Any],
    booked: list[Any],
    *,
    over: bool,
    now: datetime,
) -> dict[str, str]:
    """Pure: per opening of a run, ``booked``, ``never_opened``, or why its water is unknown.

    ``requested``: decision-service's own list. ``commands``: the actuator's record. An opening
    never opened only by proof: the device's answer, a command that was not sent, or a request
    that decision-service will hand to nobody any more because the run is over.
    """
    out: dict[str, str] = {}
    done = {row["opening"] for row in booked if row["booked"]}
    # Only a totalizer proves that a valve that opened let nothing through (as in ``_settle``). The
    # sum of the run would hide it.
    empty = {
        row["opening"]
        for row in booked
        if row["booked"] and row["m3"] == 0 and row["quality"] != "measured_meter"
    }
    asked = {str(request.get("run_opening") or "?"): request for request in requested}
    recorded = {row["opening"] for row in (*commands, *booked)}
    for number in sorted({*asked, *recorded}, key=lambda n: (len(n), n)):
        sent = [row for row in commands if row["opening"] == number and not row["never_ran"]]
        if number in empty:
            out[number] = "OPENING_ZERO_NOT_PROVEN"
        elif number in done:
            out[number] = OPENING_BOOKED
        elif any(row["delivery_state"] == "device_acked" for row in sent):
            out[number] = "OPENING_NOT_MEASURED"
        elif sent:
            row = sent[-1]
            waits = row["delivery_state"] in ("queued", "published") and row["ack_deadline"]
            said = (row["delivery_state"], row["delivery_reason"])
            out[number] = (
                WAITS_FOR_DEVICE
                if waits and now <= row["ack_deadline"]
                else ":".join(["OPENING_NOT_ANSWERED", *(part for part in said if part)])
            )
        elif number in recorded:
            begun = any(row["opening"] == number for row in booked)
            out[number] = "OPENING_NOT_MEASURED" if begun else NEVER_OPENED
        else:
            request = asked[number]
            receipt = request.get("receipt") or {}
            age = receipt.get("age_s")
            unsent = (
                request.get("state") == receipt.get("status") == "failed"
                and receipt.get("nothing_sent") is True
                and isinstance(age, int | float)
                and age >= _RECEIPT_SETTLED_SECONDS
            )
            out[number] = (
                NEVER_OPENED
                if unsent or (over and request.get("state") == "queued")
                else f"REQUEST_{request.get('state') or 'STATE_UNKNOWN'}".upper()
            )
    return out


async def openings_of_run(
    conn: Any, *, tenant_id: str, plan_id: str, state: dict[str, Any], now: datetime
) -> tuple[bool, dict[str, str], list[Any]]:
    """Whether a run is over, what is known of each opening (``run_openings``), and its bookings.

    It is over when decision-service says it ended, or its window has closed: neither a new opening
    nor one still waiting is handed out after that. ``state`` was read before this transaction, so
    no opening asked for since then can be missed.
    """
    from api.irrigation_closed_loop_runtime import OPEN_COMMANDS

    run = state["automatic_run"]
    ends = _instant(state.get("planned_end"))
    over = bool(run.get("ended_at")) or (ends is not None and now > ends + _PLAN_CLOCK_SKEW)
    commands = await conn.fetch(
        _RUN_COMMANDS_SQL,
        UUID(tenant_id),
        plan_id,
        sorted(OPEN_COMMANDS),
        list(_NEVER_RAN_DELIVERY_STATES),
    )
    rows = await conn.fetch(_RUN_BOOKINGS_SQL, UUID(tenant_id), state["dispatch_authorization_id"])
    openings = run_openings(run.get("openings") or [], commands, rows, over=over, now=now)
    return over, openings, rows


async def settle_ended_run(
    conn: Any, *, tenant_id: str, row: Any, state: dict[str, Any], now: datetime
) -> tuple[dict[str, Any] | None, list[str]]:
    """Settle a run's hold once nothing more can open: its answer, and why water is still unknown.

    Every opening that may have run must be booked; one that is not keeps the whole hold, by name.
    """
    authorization = row["authorization_id"]
    if state.get("dispatch_authorization_id") != authorization or not state.get("automatic_run"):
        return None, ["RUN_STATE_IS_NOT_THIS_RESERVATIONS"]
    await _lock_authorization(conn, tenant_id, authorization)
    over, openings, rows = await openings_of_run(
        conn, tenant_id=tenant_id, plan_id=row["execution_plan_id"], state=state, now=now
    )
    unknown = [
        f"{why}#{number}"
        for number, why in openings.items()
        if why not in (NEVER_OPENED, OPENING_BOOKED)
        and (over or why.startswith("OPENING_NOT_ANSWERED"))
    ]
    if not over or unknown:
        return None, unknown
    if OPENING_BOOKED not in openings.values():
        released = await _cancel_group(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=authorization,
            reason="run_over_nothing_opened",
        )
        return {
            "status": "released_never_ran" if released else "held_start_not_confirmed",
            "aquifer_reservation_id": str(row["reservation_id"]),
            "reservation_held": not released,
            "flags": [] if released else ["AQUIFER_SETTLEMENT_REQUIRED"],
        }, []
    return await _settle_run(
        conn, tenant_id=tenant_id, authorization_id=authorization, rows=rows
    ), []


async def note_approval_not_standing(
    conn: Any, *, plan: Any, state: dict[str, Any] | None, water: dict[str, Any] | None
) -> None:
    """The valve ran, but the owner no longer stands by the plan: keep that on the reservation.

    Its water settles like any other run's; the flag stays with every later answer about it, and
    is added to ``water``, the answer of the pass that noticed it. Call it after the run was
    recorded: every sweep takes the run's lock first and the reservation's second.
    """
    if not state or state.get("bound") is not False or not await _reservations_possible(conn):
        return
    tenant_id, authorization = str(plan.tenant_id), str(plan.authorization_id)
    correlation = _authorization_correlation(tenant_id, authorization)
    await _lock_authorization(conn, tenant_id, authorization)
    noted = False
    for rows in await _groups(conn, tenant_id, authorization):
        if (charged := _charged(rows)) is not None:
            noted = True
            await conn.execute(
                _RECORD_EVENT_SQL,
                UUID(tenant_id),
                charged["reservation_id"],
                "activated",
                uuid5(correlation, _APPROVAL_NOT_STANDING),
                correlation,
                json.dumps(
                    {
                        "flags": [_APPROVAL_NOT_STANDING],
                        "plan_state": state.get("plan_state"),
                        "review_state": state.get("review_state"),
                    }
                ),
            )
    if noted and water is not None and _APPROVAL_NOT_STANDING not in water.get("flags", []):
        water["flags"] = [*water.get("flags", []), _APPROVAL_NOT_STANDING]


async def water_held_by_unrecorded_run(
    conn: Any, *, tenant_id: str, execution_plan_id: str | None
) -> dict[str, Any] | None:
    """The water a dispatched run still holds although no as-applied record could be made of it."""
    if not await _reservations_possible(conn):
        return None
    rows = await conn.fetch(_HELD_FOR_PLAN_SQL, UUID(tenant_id), execution_plan_id)
    if not rows:
        return None
    return {
        "status": "held_run_not_recorded",
        "aquifer_reservation_id": str(rows[0]["reservation_id"]),
        "state": rows[0]["state"],
        "reservation_held": True,
        "flags": ["AQUIFER_SETTLEMENT_REQUIRED"],
    }


async def sweep_held_water(conn: Any, *, tenant_id: str) -> list[Any]:
    """The sweep's housekeeping: return water that was never used, and list what is still held.

    The answer is the dispatched openings of runs already booked whose reservation is not settled.
    Any fault here leaves the water held and never stops the settlement of the tenant's runs.
    """
    import asyncpg

    from api.irrigation_closed_loop_runtime import OPEN_COMMANDS

    try:
        async with conn.transaction():
            if not await _reservations_possible(conn):
                return []
            held = await conn.fetch(_BOOKED_BUT_HELD_SQL, UUID(tenant_id), sorted(OPEN_COMMANDS))
    except asyncpg.PostgresError:
        logger.exception("held automatic irrigation water could not be read")
        return []
    try:
        async with conn.transaction():
            released = await release_proven_never_ran(conn, tenant_id=tenant_id)
    except (AutomaticReservationRefused, ValueError, asyncpg.PostgresError):
        logger.exception("unused automatic irrigation water stays held")
    else:
        if released:
            logger.info("automatic irrigation water returned, never ran: %s", released)
    return held


async def water_still_held(conn: Any, *, tenant_id: str) -> list[Any]:
    """Every opening of the tenant that still holds water, for the sweep's account. Never raises."""
    import asyncpg

    from api.irrigation_closed_loop_runtime import OPEN_COMMANDS

    try:
        async with conn.transaction():
            if not await _reservations_possible(conn):
                return []
            return list(
                await conn.fetch(_WATER_STILL_HELD_SQL, UUID(tenant_id), sorted(OPEN_COMMANDS))
            )
    except asyncpg.PostgresError:
        logger.exception("held automatic irrigation water could not be listed")
        return []


def held_reason(row: Any, state: dict[str, Any] | str | None, *, now: datetime) -> str | None:
    """Pure: why this water is still held, or ``None`` while nothing is out of the ordinary.

    ``state``: the owner's plan state, or why it could not be read, for an opening the actuator has
    no record of.
    """
    over = now > row["ends_at"] + _PLAN_CLOCK_SKEW
    if row["delivery_state"] is not None:
        if row["delivery_state"] == "device_acked":
            return "RUN_NOT_SETTLED" if over else None
        waiting = row["delivery_state"] in ("queued", "published") and row["ack_deadline"]
        if waiting and now <= row["ack_deadline"] and not over:
            return None
        said = [row["delivery_state"], row["delivery_reason"]]
        return ":".join(["OPENING_NOT_ANSWERED", *(part for part in said if part)])
    if isinstance(state, dict):
        request = state.get("execution_request") or {}
        receipt = request.get("receipt") or {}
        if request.get("state") == "failed" and not receipt.get("nothing_sent"):
            return f"REFUSED_WITHOUT_PROOF:{receipt.get('reason')}"
        state = f"REQUEST_{request.get('state') or 'STATE_UNKNOWN'}".upper()
    return (state or "REQUEST_STATE_NOT_READ") if over else None


# ── the proof another gate can ask for ──────────────────────────────────────────────────────
async def automatic_reservation_blocker(
    conn: Any,
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    field_id: str,
    device_id: str,
    duration_ms: int,
    now: datetime | None = None,
) -> str | None:
    """``None`` when this opening's water is held right now; otherwise the named reason it is not.

    For a field that draws on a well (``aquifer_allocation_blocker`` says so); it does not ask
    that itself. Read only: no lock and no write, so it runs inside a ``read_snapshot`` transaction
    under the tenant's RLS. The id is the dispatch authorization's, as decision-service returns it
    with the claimed request, never one named in the command payload. Database errors propagate:
    the caller holds the valve when it cannot read.

    It proves a live reservation for the whole duration, not that the valve's flow stays within
    the reserved volume.
    """
    now = now or datetime.now(UTC)
    if duration_ms <= 0:  # no length to prove anything for
        return "automatic_well_reservation_outside_window"
    until = now + timedelta(milliseconds=duration_ms)
    rows = await conn.fetch(
        _PREOPEN_SQL,
        UUID(str(tenant_id)),
        dispatch_authorization_id,
        field_id,
        device_id,
        now,
        until,
    )
    charged = [row for row in rows if row["shared_resource_id"]]
    if any(row["aquifer_settled_proven_m3"] is not None for row in charged):
        return "automatic_well_reservation_settled"
    live = [row for row in charged if row["state"] in ("reserved", "active")]
    if not live:
        return "automatic_well_reservation_required"
    path = [row for row in rows if row["evaluation_id"] == live[0]["evaluation_id"]]
    if len(live) > 1 or any(row["state"] not in ("reserved", "active") for row in path):
        return "automatic_well_reservation_not_live"
    if not live[0]["for_this_opening"]:
        return "automatic_well_reservation_not_for_this_opening"
    if not live[0]["from_the_fields_well"]:
        return "automatic_well_reservation_source_changed"
    if not (live[0]["starts_at"] <= now and until <= live[0]["ends_at"]):
        return "automatic_well_reservation_outside_window"
    return None


# ── the other platform path that can name an irrigation command ─────────────────────────────
async def refuse_ungoverned_irrigation(conn: Any, *, tenant_id: str, field_id: str) -> None:
    """Phase 9's IoT queue carries no authorization or volume: a well field may not use it."""
    from api.irrigation_source_binding import aquifer_allocation_blocker

    now = datetime.now(UTC)
    blocker = await aquifer_allocation_blocker(
        conn, field_id, tenant_id=tenant_id, start=now, end=now + timedelta(days=1)
    )
    if blocker is not None:
        raise AutomaticReservationRefused("AQUIFER_IRRIGATION_REQUIRES_DISPATCH_AUTHORIZATION")
