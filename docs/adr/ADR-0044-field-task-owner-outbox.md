# ADR-0044 — Field task events go through the owner's outbox (DATA-01)

- **Status:** Accepted by the owner on 2026-12-22 ("Owner outbox"), for DATA-01's `field_tasks` cutover.
- **Supersedes:** the note in `services/field-management-service/fm_task_inspection.py` that the
  field service emits no domain events because the outbox belongs to the platform.
- **Origin:** branch `claude/data01-field-task-authority-20261222` (PR-1 of DATA-01).

## Context

DATA-01's closure criteria for `field_tasks` ask the platform's task writes to move to the owner,
`field-management-service`, with "one atomic TASK_UPDATED event per committed update". The
platform writes the task and its event in one transaction today; the `events` table belongs to the
platform, so after the move the owner cannot write the event in its own transaction.

## Decision

The owner writes each committed task change and one row in its own `field_task_event_outbox`
(v315) in the same transaction (`TASK_CREATED` / `TASK_UPDATED`, unique per task version). A
platform relay (PR-2) moves the rows into `events` idempotently and marks them delivered.

## Alternatives

- **The platform emits after the owner's reply:** simplest, but a crash between the two loses
  the event. It doesn't meet the criterion.
- **The owner calls a platform route to emit:** still not atomic with the write, and it would
  spend the last slot of the platform route budget.

## Consequences

- A task write and its event commit or roll back together, and a replay writes no second event
  (measured live, PR-1).
- PR-2 adds the relay and delegates the platform's PATCH, weather-plan and work-order writes.
  PR-3 removes the platform's SQL writes and lowers the writer baseline.
