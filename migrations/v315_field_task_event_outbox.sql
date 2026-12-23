-- DATA-01 PR-1 (owner decision 2026-12-22: owner outbox). field-management-service becomes the
-- writer of field_tasks for platform task creation and updates. A task write and its domain event
-- must commit together, and the events table belongs to the platform, so the owner records each
-- event in its own outbox in the same transaction; a platform relay (PR-2) moves the rows into
-- events idempotently (one row per task version: task_id, event_type, task_updated_at).
-- This migration adds the outbox only; no caller changes here.
BEGIN;

CREATE TABLE IF NOT EXISTS field_task_event_outbox (
    event_id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id        UUID NOT NULL,
    task_id          UUID NOT NULL,
    event_type       TEXT NOT NULL CHECK (event_type IN ('TASK_CREATED', 'TASK_UPDATED')),
    task_updated_at  TIMESTAMPTZ NOT NULL,
    payload          JSONB NOT NULL,
    actor_ref        TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    delivered_at     TIMESTAMPTZ,
    attempts         INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    UNIQUE (task_id, event_type, task_updated_at)
);
CREATE INDEX IF NOT EXISTS idx_field_task_event_outbox_pending
    ON field_task_event_outbox (created_at) WHERE delivered_at IS NULL;
-- Every read is one tenant's (RLS): the relay's pending scan and the ack lead with tenant_id
-- (v206 warns on a tenant table with no index that starts with tenant_id).
CREATE INDEX IF NOT EXISTS idx_field_task_event_outbox_tenant_pending
    ON field_task_event_outbox (tenant_id, created_at) WHERE delivered_at IS NULL;

ALTER TABLE field_task_event_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE field_task_event_outbox FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON field_task_event_outbox;
CREATE POLICY tenant_isolation ON field_task_event_outbox
    USING ((tenant_id)::text = NULLIF(current_setting('app.current_tenant', true), ''))
    WITH CHECK ((tenant_id)::text = NULLIF(current_setting('app.current_tenant', true), ''));

COMMENT ON TABLE field_task_event_outbox IS
    'Task domain events written by field-management-service with the task row (DATA-01); relayed '
    'to the platform events table by PR-2. One row per task version.';

COMMIT;
