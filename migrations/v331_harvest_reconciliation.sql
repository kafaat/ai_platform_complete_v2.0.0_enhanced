-- v331. One reviewed harvest per season. A custody sale and a finance receipt line
-- identify at most one posting each. Existing rows remain unlinked, with no backfill.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE seasons
    ADD COLUMN IF NOT EXISTS harvest_digest text,
    ADD COLUMN IF NOT EXISTS harvested_area_ha numeric(14,6),
    ADD COLUMN IF NOT EXISTS harvest_reconciled_by text,
    ADD COLUMN IF NOT EXISTS harvest_reconciled_at timestamptz;
ALTER TABLE farm_revenue_records
    ADD COLUMN IF NOT EXISTS custody_event_id bigint REFERENCES custody_chain_events(custody_event_id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS harvest_receipt_line text,
    ADD COLUMN IF NOT EXISTS harvest_reversed_amount double precision,
    ADD COLUMN IF NOT EXISTS harvest_reversal_ref text,
    ADD COLUMN IF NOT EXISTS harvest_reversed_at timestamptz,
    ADD COLUMN IF NOT EXISTS harvest_reversed_by text,
    ADD COLUMN IF NOT EXISTS harvest_reversal_reason text;

-- One posting in force per sale. A reversed one stays as history beside its correction.
CREATE UNIQUE INDEX IF NOT EXISTS farm_revenue_one_custody_sale
    ON farm_revenue_records(tenant_id,custody_event_id)
    WHERE custody_event_id IS NOT NULL AND harvest_reversal_ref IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS farm_revenue_one_receipt_line
    ON farm_revenue_records(tenant_id,harvest_receipt_line) WHERE harvest_receipt_line IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS farm_revenue_one_reversal
    ON farm_revenue_records(tenant_id,harvest_reversal_ref) WHERE harvest_reversal_ref IS NOT NULL;

-- A reviewed yield is a calibration label. An ordinary edit or a second load of lots
-- must not silently change its meaning. This release has no automatic relabelling path.
CREATE OR REPLACE FUNCTION harvest_season_seal_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    IF OLD.harvest_digest IS NOT NULL AND (
        TG_OP = 'DELETE' OR NEW.status='planned' OR
        (NEW.season_end IS NOT NULL AND NEW.season_end IS DISTINCT FROM OLD.season_end AND EXISTS (
            SELECT 1 FROM harvest_lots WHERE tenant_id=OLD.tenant_id
              AND season_id=OLD.season_id AND harvest_date > NEW.season_end
        )) OR
        ROW(NEW.harvest_digest, NEW.harvested_area_ha, NEW.harvest_reconciled_by,
            NEW.harvest_reconciled_at, NEW.actual_yield_kg_ha, NEW.tenant_id, NEW.season_id,
            NEW.field_id, NEW.crops, NEW.cultivar, NEW.sowing_date)
        IS DISTINCT FROM
        ROW(OLD.harvest_digest, OLD.harvested_area_ha, OLD.harvest_reconciled_by,
            OLD.harvest_reconciled_at, OLD.actual_yield_kg_ha, OLD.tenant_id, OLD.season_id,
            OLD.field_id, OLD.crops, OLD.cultivar, OLD.sowing_date)
    ) THEN
        RAISE EXCEPTION 'harvest_seal_immutable' USING ERRCODE = '55000';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS harvest_season_seal ON seasons;
CREATE TRIGGER harvest_season_seal BEFORE UPDATE OR DELETE ON seasons
FOR EACH ROW EXECUTE FUNCTION harvest_season_seal_guard();

-- Serialize incoming lots with the same season FOR UPDATE used by reconciliation.
-- Custody changes can move a lot after sealing without changing its crop or weight.
CREATE OR REPLACE FUNCTION harvest_sealed_lot_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    sealed text;
BEGIN
    IF TG_OP <> 'INSERT' AND OLD.season_id IS NOT NULL THEN
        SELECT harvest_digest INTO sealed FROM seasons
            WHERE tenant_id=OLD.tenant_id AND season_id=OLD.season_id FOR SHARE;
        IF sealed IS NOT NULL THEN
            RAISE EXCEPTION 'harvest_seal_immutable' USING ERRCODE = '55000';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF NEW.season_id IS NOT NULL THEN
        SELECT harvest_digest INTO sealed FROM seasons
            WHERE tenant_id=NEW.tenant_id AND season_id=NEW.season_id AND field_id=NEW.field_id FOR SHARE;
        IF NOT FOUND OR sealed IS NOT NULL THEN
            RAISE EXCEPTION 'harvest_season_unavailable_or_sealed' USING ERRCODE = '55000';
        END IF;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS harvest_sealed_lot ON harvest_lots;
CREATE TRIGGER harvest_sealed_lot BEFORE INSERT OR DELETE OR UPDATE OF season_id,crop ON harvest_lots
FOR EACH ROW EXECUTE FUNCTION harvest_sealed_lot_guard();

-- A second weighing would make the sealed set unverifiable forever. Lock the lot
-- before reading the seal, in the same order used by the existing custody handler.
CREATE OR REPLACE FUNCTION harvest_sealed_weighing_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    sid text;
BEGIN
    SELECT season_id INTO sid FROM harvest_lots
        WHERE tenant_id=NEW.tenant_id AND harvest_lot_id=NEW.harvest_lot_id FOR SHARE;
    IF NOT FOUND OR EXISTS (
        SELECT 1 FROM seasons WHERE tenant_id=NEW.tenant_id AND season_id=sid
          AND harvest_digest IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'harvest_seal_immutable' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS harvest_sealed_weighing ON custody_chain_events;
CREATE TRIGGER harvest_sealed_weighing BEFORE INSERT ON custody_chain_events
FOR EACH ROW WHEN (NEW.event_type='harvest') EXECUTE FUNCTION harvest_sealed_weighing_guard();

-- The original price, quantity, evidence, amount and actor survive a full revenue
-- reversal. A financial reversal makes no assertion about physical stock returns.
CREATE OR REPLACE FUNCTION harvest_revenue_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    receipt text;
BEGIN
    IF TG_OP = 'DELETE' AND OLD.custody_event_id IS NULL THEN RETURN OLD; END IF;
    IF TG_OP <> 'DELETE' AND NEW.custody_event_id IS NULL AND
       (TG_OP='INSERT' OR OLD.custody_event_id IS NULL) AND
       NEW.harvest_receipt_line IS NULL AND NEW.harvest_reversal_ref IS NULL AND
       NEW.harvest_reversed_amount IS NULL AND NEW.harvest_reversed_at IS NULL AND
       NEW.harvest_reversed_by IS NULL AND NEW.harvest_reversal_reason IS NULL AND
       lower(btrim(NEW.source)) <> 'harvest_custody' THEN
        -- Manual entries carry no receipt. Serialize with the season lock and
        -- fail closed for an amount already backed by custody, even if refunded.
        PERFORM 1 FROM seasons WHERE tenant_id=NEW.tenant_id AND season_id=NEW.season_id FOR SHARE;
        IF FOUND AND EXISTS (
            SELECT 1 FROM farm_revenue_records r
             WHERE r.tenant_id=NEW.tenant_id AND r.season_id=NEW.season_id
               AND r.custody_event_id IS NOT NULL AND upper(trim(NEW.currency))=r.currency
               AND COALESCE(r.harvest_reversed_amount,r.amount)::numeric=NEW.amount::numeric
        ) THEN
            RAISE EXCEPTION 'possible_harvest_revenue_requires_review' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;
    -- One tenant-wide receipt namespace, including simultaneous claims in other seasons.
    IF TG_OP='INSERT' OR (TG_OP='UPDATE' AND NEW.harvest_reversal_ref IS DISTINCT FROM OLD.harvest_reversal_ref) THEN
        receipt := COALESCE(NEW.harvest_reversal_ref,NEW.harvest_receipt_line);
        IF receipt IS NOT NULL THEN
            PERFORM pg_advisory_xact_lock(hashtextextended(NEW.tenant_id::text || ':' || receipt, 322));
            IF EXISTS (
                SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=NEW.tenant_id
                  AND (r.harvest_receipt_line=receipt OR r.harvest_reversal_ref=receipt)
            ) THEN
                RAISE EXCEPTION 'harvest_receipt_conflict' USING ERRCODE = '23505';
            END IF;
        END IF;
    END IF;
    IF TG_OP = 'INSERT' AND NEW.source='harvest_custody' AND
       NULLIF(btrim(NEW.harvest_receipt_line),'') IS NOT NULL AND NEW.harvest_reversal_ref IS NULL
       AND NEW.harvest_reversed_amount IS NULL AND NEW.harvest_reversed_at IS NULL
       AND NEW.harvest_reversed_by IS NULL AND NEW.harvest_reversal_reason IS NULL
       AND NULLIF(btrim(NEW.created_by),'') IS NOT NULL
       AND NEW.amount > 0 AND NEW.amount < 'Infinity'::double precision AND NEW.unit_price > 0
       AND NEW.unit='kg' AND NEW.quantity > 0 AND NEW.currency ~ '^[A-Z]{3}$'
       AND EXISTS (
           SELECT 1 FROM custody_chain_events e
           JOIN harvest_lots l ON l.tenant_id=e.tenant_id AND l.harvest_lot_id=e.harvest_lot_id
           JOIN seasons s ON s.tenant_id=l.tenant_id AND s.season_id=l.season_id AND s.field_id=l.field_id
           WHERE e.tenant_id=NEW.tenant_id AND e.custody_event_id=NEW.custody_event_id
             AND e.event_type='sales' AND e.quantity_kg::double precision=NEW.quantity
             AND (e.quantity_kg * NEW.unit_price::text::numeric)::double precision=NEW.amount
             AND NEW.revenue_date=(e.occurred_at AT TIME ZONE 'UTC')::date AND l.crop=NEW.product_name
             AND l.field_id=NEW.field_id AND l.season_id=NEW.season_id AND s.harvest_digest IS NOT NULL
       ) THEN
        RETURN NEW;
    END IF;
    IF TG_OP='UPDATE' AND OLD.custody_event_id IS NOT NULL AND OLD.harvest_reversal_ref IS NULL
       AND NEW.amount=0 AND NEW.harvest_reversed_amount=OLD.amount
       AND NEW.harvest_reversal_ref <> OLD.harvest_receipt_line
       AND NEW.harvest_reversed_at IS NOT NULL AND NULLIF(btrim(NEW.harvest_reversed_by),'') IS NOT NULL
       AND NULLIF(btrim(NEW.harvest_reversal_ref),'') IS NOT NULL
       AND NULLIF(btrim(NEW.harvest_reversal_reason),'') IS NOT NULL
       AND to_jsonb(OLD) - ARRAY['amount','harvest_reversed_amount','harvest_reversal_ref',
           'harvest_reversed_at','harvest_reversed_by','harvest_reversal_reason']
       = to_jsonb(NEW) - ARRAY['amount','harvest_reversed_amount','harvest_reversal_ref',
           'harvest_reversed_at','harvest_reversed_by','harvest_reversal_reason'] THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'harvest_revenue_immutable' USING ERRCODE = '55000';
END $$;
DROP TRIGGER IF EXISTS harvest_revenue_proof ON farm_revenue_records;
CREATE TRIGGER harvest_revenue_proof BEFORE INSERT OR UPDATE OR DELETE ON farm_revenue_records
FOR EACH ROW EXECUTE FUNCTION harvest_revenue_guard();
COMMIT;
