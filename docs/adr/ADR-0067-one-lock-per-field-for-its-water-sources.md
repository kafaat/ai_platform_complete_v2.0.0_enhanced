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
- **A stop, a close, a cancellation, a confirmation and a settlement never take it, and never wait
  behind somebody who does.** With farm scope enforced a stop by anyone but the owner takes the
  `fields` row `FOR SHARE`, and a cancellation needs its execution's row. So whoever holds one of
  those never waits: `change_field_sources` (which holds `fields`) and the approval and the start of
  a manual run (which hold the execution) try the lock once and answer 503 `write_in_progress`. The
  edit takes its source and assignment rows `NOWAIT` for the same reason.
  Registering a new source takes no field lock; as before, it may wait up to 2 s for another
  registration on the same farm.
  One wait remains, as before this lock: an approval holds its own execution's row while it asks the
  activation gate, so a cancellation of that same execution can wait for the call (up to 5 s).
  Nothing is approved or running then.
- **Only an automatic opening waits**, holding nothing a stop needs: up to `LOCK_WAIT_S` (2 s) for
  each field, then 503 `AQUIFER_FIELD_SOURCE_BEING_CHANGED`, because that route reports any other
  503 as decision-service being down.
- **The activation gate is asked before the lock.** It is a network call of up to 5 s. The approval
  and the opening first read, without the lock, whether the field is on a well; if so they ask the
  gate (`ask_before_locking`), take the lock and read again. The answer is applied where the
  reservation asks for it, in the same transaction. If the field became a well field between the two
  reads, the gate was not asked, and nothing is reserved: 503, try again. An opening's retry that
  reuses water already held asks the gate too and ignores the answer, so it can take up to 5 s longer
  while the gate is down.
- **A refusal of the gate counts only while the field is on a well.** If its sources change between
  the two reads: suspended and restored, the refusal stands (403); moved to another well, the budget
  named is no longer its own (409); **no longer on a well, it is treated as any field without one**:
  a manual run is approved without a reservation, and an automatic opening goes on with
  `reservation_held: false` and `WATER_SOURCE_NOT_ON_RECORD`. That is deliberate. The gate guards the
  reservation of well water, and there is none to reserve; the second read is the one that holds.
- **A deadlock is "try again".** SQLSTATE 40P01 and 55P03 answer 503 `write_in_progress` in the
  manual transition and in the edit; an automatic opening answers 503
  `AQUIFER_RESERVATION_UNAVAILABLE`.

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

A script written by hand can still deadlock: it updates a source row (step 5) and then inserts an
assignment (step 2), or it inserts for several fields in another order than somebody else. **A
script takes the locks of all its fields first, in the order of the key**; the statement is in the
header of v353.

Battery locks (PR 2273) come **before** this lock: a battery hold later locks `fields`, which an edit
of sources holds when it asks for this one.

## Alternatives

- **Take the lock before `fields` in the edit.** A limited user's approval holds `fields` first, so
  the two would deadlock.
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
- An approval or a start that meets an edit of the same field's sources, or another approval or start
  on that field, is refused at once instead of queued. The person repeats it.
- A change of a source's type is refused outside READ COMMITTED (SQLSTATE 25000,
  `water_source_change_requires_read_committed`): an older snapshot would miss a newer assignment.
- Each field is one lock in PostgreSQL's shared lock table until the commit. A very large erase or
  change of type runs in batches.
- Not covered: a field with no assignment whose well is found through its season's capability graph;
  the graph's writer takes no lock. The machine's pre-open check stays a read that locks nothing.
