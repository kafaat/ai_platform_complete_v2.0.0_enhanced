BEGIN;
SET LOCAL lock_timeout = '15s';
-- This projection is rebuildable from the retained canonical receipts.
DROP TRIGGER IF EXISTS scouting_draft_publish_replay_receipt ON scouting_task_drafts;
DROP FUNCTION IF EXISTS record_scouting_draft_replay_receipt();
DROP TABLE IF EXISTS scouting_draft_replay_receipts;
COMMIT;
