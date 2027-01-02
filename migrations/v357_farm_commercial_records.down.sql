BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL row_security = off;
DO $$
BEGIN
    LOCK TABLE custody_chain_events, market_sales_listings IN ACCESS EXCLUSIVE MODE;
    IF to_regclass('public.farm_commercial_records') IS NOT NULL THEN
        LOCK TABLE farm_commercial_records IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM farm_commercial_records) THEN
            RAISE EXCEPTION 'Rollback would discard commercial records';
        END IF;
    END IF;
    IF EXISTS (SELECT FROM custody_chain_events WHERE event_type='manufacturing'
        OR (event_type='harvest' AND event_details ? 'scale_ticket')) THEN
        RAISE EXCEPTION 'Rollback would remove custody evidence safeguards';
    END IF;
END $$;
DROP INDEX IF EXISTS uq_manufacturing_batch;
DROP INDEX IF EXISTS uq_manufacturing_output;
DROP INDEX IF EXISTS uq_harvest_scale_ticket;
ALTER TABLE custody_chain_events DROP CONSTRAINT IF EXISTS custody_manufacturing_mass;
ALTER TABLE custody_chain_events DROP CONSTRAINT IF EXISTS custody_chain_events_event_type_check;
ALTER TABLE custody_chain_events ADD CONSTRAINT custody_chain_events_event_type_check
    CHECK (event_type IN ('harvest','storage','quality_check','transport','sales'));
ALTER TABLE harvest_lots DROP CONSTRAINT IF EXISTS harvest_lots_status_check;
ALTER TABLE harvest_lots ADD CONSTRAINT harvest_lots_status_check
    CHECK (status IN ('harvested','stored','in_transit','at_market','sold','rejected'));
ALTER TABLE market_sales_listings
    DROP COLUMN IF EXISTS brand_entitlement_id, DROP COLUMN IF EXISTS brand_id,
    DROP COLUMN IF EXISTS brand_name, DROP COLUMN IF EXISTS brand_owner_id,
    DROP COLUMN IF EXISTS brand_owner;
DROP FUNCTION IF EXISTS public.field_record_commercial(uuid,text,uuid,jsonb);
DROP TABLE IF EXISTS farm_commercial_records;
DROP FUNCTION IF EXISTS commercial_history_guard();
COMMIT;
