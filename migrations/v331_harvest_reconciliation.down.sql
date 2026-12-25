BEGIN;
SET LOCAL lock_timeout = '15s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                     WHERE rolname=current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'rollback requires visibility of all tenants';
    END IF;
    LOCK TABLE seasons, harvest_lots, custody_chain_events, farm_revenue_records IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM seasons s WHERE to_jsonb(s)->>'harvest_digest' IS NOT NULL)
       OR EXISTS (SELECT 1 FROM farm_revenue_records r WHERE to_jsonb(r)->>'custody_event_id' IS NOT NULL) THEN
        RAISE EXCEPTION 'reviewed harvest or revenue present; owner-reviewed retention plan required';
    END IF;
END $$;
DROP TRIGGER IF EXISTS harvest_revenue_proof ON farm_revenue_records;
DROP TRIGGER IF EXISTS harvest_sealed_weighing ON custody_chain_events;
DROP TRIGGER IF EXISTS harvest_sealed_lot ON harvest_lots;
DROP TRIGGER IF EXISTS harvest_season_seal ON seasons;
DROP FUNCTION IF EXISTS harvest_revenue_guard();
DROP FUNCTION IF EXISTS harvest_local_sale_day(uuid,text,timestamptz);
DROP FUNCTION IF EXISTS harvest_sealed_weighing_guard();
DROP FUNCTION IF EXISTS harvest_sealed_lot_guard();
DROP FUNCTION IF EXISTS harvest_in_season_window(seasons,date,text);
DROP FUNCTION IF EXISTS harvest_season_seal_guard();
ALTER TABLE farm_revenue_records
    DROP COLUMN IF EXISTS custody_event_id, DROP COLUMN IF EXISTS harvest_receipt_line,
    DROP COLUMN IF EXISTS harvest_reversed_amount, DROP COLUMN IF EXISTS harvest_reversal_ref,
    DROP COLUMN IF EXISTS harvest_linked_by, DROP COLUMN IF EXISTS harvest_supersedes_line,
    DROP COLUMN IF EXISTS distinct_from_receipt_line,
    DROP COLUMN IF EXISTS harvest_reversed_at, DROP COLUMN IF EXISTS harvest_reversed_by,
    DROP COLUMN IF EXISTS harvest_reversal_reason;
ALTER TABLE seasons DROP COLUMN IF EXISTS harvest_digest, DROP COLUMN IF EXISTS harvested_area_ha,
    DROP COLUMN IF EXISTS harvest_reconciled_by, DROP COLUMN IF EXISTS harvest_reconciled_at;
COMMIT;
