# ADR-0051 — A field activity's lifecycle runs on its own row (v319)

- **Status:** Proposed. It changes the activities contract and adds migration v319, so it needs
  the owner's acceptance.
- **Date:** 2026-12-23
- **Scope:** `migrations/v319_activity_lifecycle.sql`; `POST /api/v1/fields/{field_id}/activities`
  in `services/sahool-platform/api/routers/fields.py`; `api/field_aggregate.py`;
  `api/field_models.py`; `core/farm_operations_ledger.py` (stock return); the mobile activities
  feature.
- **Origin:** gap ACTIVITY-LIFECYCLE-CREATE-ONLY-01 (owner priority P1, package F180-N02), branch
  `claude/activity-lifecycle-20261223`.

## Context

An activity could only be created. Marking a planned activity done meant logging a new activity
with `performed_on`, so the plan and its execution were two rows; the mobile outbox even named
that create `activity_complete`. Nothing recorded who executed an activity, when, or what was
actually applied, and the input ledger could not tell an execution from a duplicate. The table
is owned and written by the platform alone (`docs/architecture/db_ownership.yml`), so the change
belongs here; no other service delegates.

## Decision

1. **One row, one lifecycle.** planned → in_progress → done; planned|in_progress → cancelled;
   planned → skipped stays for older data. done, skipped and cancelled are terminal. Changing a
   done activity's actuals is a **correction**: it needs a reason and appends a journal entry.
2. **Optimistic concurrency.** `activities.version` is bumped by exactly one on every lifecycle
   change; a command carries `expected_version`. Two devices completing at once: one wins, the
   other gets 409 `activity_version_conflict` with the current row.
3. **Consumption exactly once.** `activities.input_journal` is append-only: at most one
   `completion` entry (the actual quantity), then `correction` entries carrying the delta. The
   input ledger keeps reading the done row's `details` (one row per activity, corrected in place),
   and the journal records the movement. A named `inventory_batch_id` is deducted on completion
   and moved by the delta on correction, behind the farm ledger's existing flag
   `FEATURE_LEDGER_INVENTORY_DEDUCTION` (off by default) and its rules (`inventory:manage`,
   Idempotency-Key, lock, tenant, item and unit checks, no negative stock).
   A correction moves stock only when the completion itself moved it, and by the difference from
   the quantity actually deducted (the journal's `stock_quantity`), so an activity completed
   before the flag was on never returns stock it did not take.
4. **The database enforces it too.** v319 adds checks (one completion; only done consumes), a
   BEFORE UPDATE trigger (legal moves only; a version bump on any column change except a
   foreign-key action such as a deleted season; done changes only with a new journal entry;
   journal append-only) and a BEFORE DELETE trigger: an executed activity is not deleted on its
   own, while deleting its field still cascades. A writer that bypasses the platform is refused.
5. **No new route.** The domain route budget has 3 left. The existing
   `POST /api/v1/fields/{field_id}/activities` takes either the old create body (201, unchanged
   Idempotency digest) or, with `activity_id`, a lifecycle command (200). The list and create
   responses add the lifecycle fields; the old fields are unchanged.
6. **Events and PHI.** Every lifecycle event carries the row version, the command and the
   journal delta, so two same-day corrections are two events under the daily dedup. Completing
   a harvest runs the PHI gate with the override given in that command only; an override stored
   when the harvest was planned does not carry over.
7. **Mobile completes the row.** Tapping an open activity completes it with `activity_id` and
   `expected_version`; the old "log a done activity" create stays for unplanned work, and
   already-queued outbox entries replay as before.

## Alternatives

- **`PATCH /api/v1/fields/{field_id}/activities/{activity_id}`:** the clearest REST shape, but it
  spends one of the last three domain routes and moves generated route inventories now, against
  the generation barrier. Can replace decision 5 later without a schema change.
- **A separate consumption table:** a new platform-owned table is a new identity under the
  platform shrink ratchet; the journal column keeps the same guarantees on the owner's row.
- **Application checks only:** two writers (or a future one) could still double-consume or move
  a terminal status; the trigger and checks make the invariants hold for any writer.

## Consequences

- Readers that select the new columns need v319. The schema probe contract moves with the
  manifest, so a platform deployed before the migration fails readiness rather than answering.
- Earlier duplicate pairs (a planned row and its separately logged done row) stay as they were;
  nothing merges them.
- `operation.*.started` stays reserved without a producer: starting emits `activity.recorded`
  with status `in_progress`, completion emits the operation event once, a correction emits
  `activity.recorded`.
