-- v297: a budgeted source node names its water source (O7, owner decision 2026-12-02).
-- Design: docs/farmland/AQUIFER_BUDGET_DESIGN.md §6 O7. Before this, nothing proved that the
-- hydraulic 'source' node charged with an aquifer share belonged to the field's well source:
-- irrigation_hydraulic_nodes.asset_ref is free text (v171). The lab's O7 cases (an unbound
-- node, and a node of another source in the same project) both reserved.
--   * water_source_id is a composite FK (water_source_id, tenant_id) to irrigation_water_sources,
--     so a node can only name a source of its own tenant; ON DELETE RESTRICT keeps the proof.
--   * only a 'source' node may carry it.
--   * the column stays NULLable: existing nodes are not guessed. The reservation resolver
--     refuses an unbound node (AQUIFER_BUDGET_NODE_SOURCE_UNBOUND) and a node of another
--     source (AQUIFER_BUDGET_NODE_SOURCE_MISMATCH), so an unbound well field stays blocked.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE irrigation_hydraulic_nodes ADD COLUMN IF NOT EXISTS water_source_id UUID;

ALTER TABLE irrigation_hydraulic_nodes
    DROP CONSTRAINT IF EXISTS fk_hydraulic_node_water_source,
    DROP CONSTRAINT IF EXISTS ck_hydraulic_node_water_source_kind;
ALTER TABLE irrigation_hydraulic_nodes
    ADD CONSTRAINT fk_hydraulic_node_water_source
        FOREIGN KEY (water_source_id, tenant_id)
        REFERENCES irrigation_water_sources (id, tenant_id) ON DELETE RESTRICT,
    ADD CONSTRAINT ck_hydraulic_node_water_source_kind
        CHECK (water_source_id IS NULL OR node_type = 'source');

CREATE INDEX IF NOT EXISTS ix_hydraulic_nodes_water_source
    ON irrigation_hydraulic_nodes (tenant_id, water_source_id)
    WHERE water_source_id IS NOT NULL;

COMMENT ON COLUMN irrigation_hydraulic_nodes.water_source_id IS
    'v297/O7: the water source a source node draws on. Required by the aquifer reservation resolver; NULL = unbound, never charged with a share.';

COMMIT;
