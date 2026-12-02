-- Roll back v297. It removes the node-to-source proof and reopens O7. Refused once any node
-- records a binding: dropping it would discard which source a node draws on.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE irrigation_hydraulic_nodes IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM irrigation_hydraulic_nodes WHERE water_source_id IS NOT NULL) THEN
        RAISE EXCEPTION 'cannot discard recorded hydraulic node water-source bindings';
    END IF;
END $$;
DROP INDEX IF EXISTS ix_hydraulic_nodes_water_source;
ALTER TABLE irrigation_hydraulic_nodes
    DROP CONSTRAINT IF EXISTS ck_hydraulic_node_water_source_kind,
    DROP CONSTRAINT IF EXISTS fk_hydraulic_node_water_source,
    DROP COLUMN IF EXISTS water_source_id;
COMMIT;
