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

The relay writes, commits, and only then acks. An ack inside the platform's open transaction loses
the event when the commit fails, because the owner no longer offers it. A failure after the commit
brings the same row back, so the relay recognises it by the outbox row's id
(`payload.owner_event_id`) under a per-tenant advisory lock. `emit_event` can't do that: v18
deduplicates on the payload and the calendar day, v318 only on a command id, and
`events.command_id` refers to `commands`. No new column or index is needed: the check reads the
`(entity_type, entity_id, ...)` index.
An event the platform can't write stays pending and is counted and logged; the others go through.

The owner commits its write on its own, so a platform route that calls it makes its own refusals
and writes first and the owner call last. A 409 or a failure on the platform side then leaves the
task unchanged and publishes nothing, and an owner refusal rolls the platform's part back.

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
