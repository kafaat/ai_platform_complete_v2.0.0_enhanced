-- Preserve recorded receipts during rollback.
BEGIN;
SET LOCAL row_security = off;
DO $$ BEGIN
    IF to_regclass('scouting_task_drafts') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM scouting_task_drafts) THEN
            RAISE EXCEPTION 'scouting_drafts_down_requires_empty_table';
        END IF;
    END IF;
END $$;
DROP TABLE IF EXISTS scouting_task_drafts;
COMMIT;
