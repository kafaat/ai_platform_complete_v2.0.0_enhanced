# ADR-0067 — One lock per field for its water sources

- **Status:** The build was approved by the owner on 2026-12-31 («نعم أوافق مع رفع السقف»), as one of
  four pieces on separate branches with no merge, no deployment and no application of a migration.
  Applying v353 needs its own approval.
- **Date:** 2026-12-31
- **Gap:** `AQUIFER-RESERVATION-ASSIGNMENT-RACE-UNSERIALIZED-01`.

## Context

A reservation asks "does this field draw on a well?", then writes. The question reads
`field_irrigation_source_assignments` and the `source_type` of each source. Nothing ordered that read
against a change of either table. Five interleavings follow, each reproduced on PostgreSQL 16 with
two connections:

| | Change | Result without the lock |
|---|---|---|
| A | a well is assigned after the re-check, before the reservation commits | reserved with no budget, field on a well |
| B | the same, not yet committed at the re-check | both commit |
| C | the field's well assignment is suspended under an open budgeted reservation | not held back |
| D | a second well is assigned, not yet committed | charged to one well, field on two |
| E | a source the field uses is reclassified to `well` | reserved with no budget |

`FOR SHARE` cannot fix A, B and D: there is no row to lock before the insert. SERIALIZABLE is not
available, because the reservation adapter must read what a lock holder has just committed.

## Decision

One advisory transaction lock per tenant and field:
`hashtextextended('field-water-source:' || tenant_id || ':' || field_id, 0)`.

- **Who takes it in the platform** (`lock_field_water_sources` in `api/irrigation_source_binding.py`):
  the reservation, after the activation gate and before its re-check; approving or starting a manual
  run; reserving for an automatic opening; and `change_field_sources`, the platform's own edit.
- **Who takes it in the database** (v353 triggers): every insert, update and delete of an assignment,
  and every change of a source's type or identity, for each field with an active assignment to it.
  Deleting a source cascades to its assignments, so the first of these covers it. A script or
  another login is therefore ordered as well.
- **A wait is short.** The platform waits `LOCK_WAIT_S` (2 s), then answers 503 and writes nothing:
  `write_in_progress`, or `AQUIFER_FIELD_SOURCE_BEING_CHANGED` for an automatic opening, because that
  route reports any other 503 as decision-service being down.
- **A stop, a close, a cancellation, a confirmation and a settlement never take it.**

### Lock order

1. the row that names the work (`irrigation_manual_executions`, or `fields` for an edit of sources);
2. **the field's water-source lock**;
3. the authorization and dose locks of an automatic run;
4. the hydraulic nodes, in the adapter's order;
5. source, node and assignment rows;
6. the aquifer, then its budget row.

The database cannot always keep that order: when a trigger runs for an UPDATE or a DELETE, PostgreSQL
has already locked the row (step 5), and waiting for step 2 could deadlock. So the triggers wait only
on INSERT. On UPDATE and DELETE they try once and refuse with SQLSTATE 55P03
(`field_water_source_in_use`); nothing changes and the statement is run again. An insert also holds
the source row `FOR SHARE`, because a change of type cannot see an assignment that is not committed.

## Alternatives

- **Lock the `fields` row.** It has many unrelated writers, and assignments have no foreign key to it.
- **A trigger that always waits.** Simpler to explain, but the reservation or the edit could be the
  one PostgreSQL ends as a deadlock victim.
- **Only in the application.** One writer exists today, but SQL by hand is how sources were assigned
  before it, and the gap asks for every writer.
- **Refuse a source change while a reservation is held.** That is a rule about business, not about
  order. A change after the commit stays allowed, and the reservation is then stopped by the existing
  checks (`AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED`, `automatic_well_reservation_source_changed`).

## Consequences

- The code runs on a database without v353: the platform's edit and its reservations are already
  ordered, and any other writer is as unordered as before. v353 works with the older platform too,
  but then a reservation takes no lock, so nothing is ordered. Both are needed for the guarantee.
- A login that inserts assignments needs SELECT and UPDATE (or DELETE) on `irrigation_water_sources`,
  for the `FOR SHARE`. The platform's login has them.
- A bulk change of assignments or source types may be refused while a field is being reserved, or in
  the instant after the transaction it waited for commits (PostgreSQL wakes a row waiter just before
  it frees the advisory lock). It is safe to repeat.
- Not covered: a field with no assignment whose well is found through its season's capability graph;
  the graph's writer takes no lock. The machine's pre-open check stays a read that locks nothing.
