BEGIN;
SET LOCAL lock_timeout = '15s';
-- This projection is rebuildable from the retained canonical receipts.
DROP TABLE IF EXISTS scouting_draft_replay_receipts;
COMMIT;
