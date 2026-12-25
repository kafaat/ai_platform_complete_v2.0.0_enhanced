-- v331. One reviewed harvest per season. A custody sale has at most one live posting.
-- Replacements retain their reversed predecessors. Existing rows remain unlinked, with no backfill.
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
    ADD COLUMN IF NOT EXISTS harvest_supersedes_line text,
    ADD COLUMN IF NOT EXISTS harvest_linked_by text,
    ADD COLUMN IF NOT EXISTS distinct_from_receipt_line text,
    ADD COLUMN IF NOT EXISTS harvest_reversed_amount double precision,
    ADD COLUMN IF NOT EXISTS harvest_reversal_ref text,
    ADD COLUMN IF NOT EXISTS harvest_reversed_at timestamptz,
    ADD COLUMN IF NOT EXISTS harvest_reversed_by text,
    ADD COLUMN IF NOT EXISTS harvest_reversal_reason text;

-- Replace the previous draft's unconditional uniqueness without losing traceability.
CREATE UNIQUE INDEX IF NOT EXISTS farm_revenue_one_live_custody_sale
    ON farm_revenue_records(tenant_id,custody_event_id)
    WHERE custody_event_id IS NOT NULL AND harvest_reversal_ref IS NULL;
DROP INDEX IF EXISTS farm_revenue_one_custody_sale;
CREATE UNIQUE INDEX IF NOT EXISTS farm_revenue_one_replacement
    ON farm_revenue_records(tenant_id,harvest_supersedes_line) WHERE harvest_supersedes_line IS NOT NULL;
CREATE INDEX IF NOT EXISTS farm_revenue_custody_history
    ON farm_revenue_records(tenant_id,custody_event_id) WHERE custody_event_id IS NOT NULL;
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

-- An explicit end is inclusive. For older open-ended seasons, the next
-- sowing of this crop starts a new window, including on the sowing day.
-- Use the same rule for pre-seal reads and for inserts racing the seal.
CREATE OR REPLACE FUNCTION harvest_in_season_window(s seasons, harvested date, lot_crop text)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER AS $$
    SELECT harvested >= s.sowing_date
      AND (nullif(trim(lot_crop),'') IS NULL OR s.crops ? lot_crop)
      AND CASE WHEN s.season_end IS NOT NULL THEN harvested <= s.season_end
               ELSE NOT EXISTS (
                 SELECT 1 FROM seasons n
                  WHERE n.tenant_id=s.tenant_id AND n.field_id=s.field_id
                    AND n.status IN ('active','closed')
                    AND n.sowing_date>s.sowing_date AND n.sowing_date<=harvested
                    AND (n.crops ? lot_crop OR
                         (nullif(trim(lot_crop),'') IS NULL AND n.crops=s.crops))
               ) END
$$;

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
    ELSE
        -- A concurrent unassigned lot in the same harvest window must be seen by
        -- the review after its season lock, or be refused if the seal won first.
        FOR sealed IN
            SELECT harvest_digest FROM seasons s
            WHERE tenant_id=NEW.tenant_id AND field_id=NEW.field_id
              AND harvest_in_season_window(s, NEW.harvest_date, NEW.crop)
            ORDER BY season_id FOR SHARE
        LOOP
            IF sealed IS NOT NULL THEN
                RAISE EXCEPTION 'harvest_season_unavailable_or_sealed' USING ERRCODE = '55000';
            END IF;
        END LOOP;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS harvest_sealed_lot ON harvest_lots;
CREATE TRIGGER harvest_sealed_lot BEFORE INSERT OR DELETE OR UPDATE OF season_id,crop,harvest_date,field_id,tenant_id ON harvest_lots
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

-- Legacy manual sales can be dated on the farm's civil day. Only an explicit
-- match may use this alternative. The custody timestamp itself never changes.
CREATE OR REPLACE FUNCTION harvest_local_sale_day(tid uuid, fid text, sold_at timestamptz)
RETURNS date LANGUAGE plpgsql STABLE SECURITY INVOKER AS $$
DECLARE
    tz text;
BEGIN
    IF to_regclass('farms') IS NULL THEN RETURN NULL; END IF;
    SELECT to_jsonb(f)->>'timezone' INTO tz FROM farms f JOIN fields x
      ON x.tenant_id=f.tenant_id AND x.farm_id=f.farm_id
      WHERE x.tenant_id=tid AND x.field_id=fid;
    IF tz IS NULL OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names WHERE name=tz)
    THEN RETURN NULL; END IF;
    RETURN (sold_at AT TIME ZONE tz)::date;
END $$;

-- The original price, quantity, evidence, amount and actor survive a full revenue
-- reversal. A financial reversal makes no assertion about physical stock returns.
CREATE OR REPLACE FUNCTION harvest_revenue_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    receipt text;
    -- The spaces Python's str.strip removes. btrim alone removes the plain one, and a currency
    -- typed as 'USD' and a line break would pass every comparison below as another currency.
    cur CONSTANT text := upper(btrim(NEW.currency,
        E'\t\n\x0b\f\r\x1c\x1d\x1e\x1f \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005'
        '\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000'));
BEGIN
    IF TG_OP = 'DELETE' AND OLD.custody_event_id IS NULL
       AND OLD.harvest_receipt_line IS NULL THEN RETURN OLD; END IF;
    IF TG_OP <> 'DELETE' AND NEW.custody_event_id IS NULL AND
       (TG_OP='INSERT' OR (OLD.custody_event_id IS NULL AND OLD.harvest_receipt_line IS NULL)) AND
       NEW.harvest_supersedes_line IS NULL AND NEW.harvest_linked_by IS NULL AND
       NEW.distinct_from_receipt_line IS NULL AND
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
               AND r.custody_event_id IS NOT NULL AND r.currency=cur
               AND COALESCE(r.harvest_reversed_amount,r.amount)::numeric=NEW.amount::numeric
        ) THEN
            RAISE EXCEPTION 'possible_harvest_revenue_requires_review' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;
    -- Typed income beside receipts is distinct only on explicit evidence, whatever its amount.
    IF TG_OP='INSERT' AND NEW.custody_event_id IS NULL THEN
        PERFORM 1 FROM seasons WHERE tenant_id=NEW.tenant_id AND season_id=NEW.season_id
            AND field_id=NEW.field_id AND harvest_digest IS NOT NULL FOR SHARE;
        IF NOT FOUND OR NEW.distinct_from_receipt_line IS NULL OR NEW.harvest_receipt_line IS NULL
           OR NULLIF(btrim(NEW.harvest_receipt_line),'') IS NULL OR NEW.harvest_supersedes_line IS NOT NULL
           OR NEW.harvest_linked_by IS NOT NULL OR NEW.harvest_reversal_ref IS NOT NULL
           OR NEW.harvest_reversed_amount IS NOT NULL OR NEW.harvest_reversed_at IS NOT NULL
           OR NEW.harvest_reversed_by IS NOT NULL OR NEW.harvest_reversal_reason IS NOT NULL
           OR NULLIF(btrim(NEW.created_by),'') IS NULL OR lower(btrim(NEW.source))='harvest_custody'
           OR NOT EXISTS (
              SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=NEW.tenant_id
              AND r.field_id=NEW.field_id AND r.season_id=NEW.season_id
              AND r.custody_event_id IS NOT NULL AND r.currency=cur
              AND r.harvest_receipt_line=NEW.distinct_from_receipt_line
              -- A reversed sale can be named only when none of this currency still stands.
              AND (r.harvest_reversal_ref IS NULL
                   OR NOT EXISTS (SELECT 1 FROM farm_revenue_records e
                     WHERE e.tenant_id=NEW.tenant_id AND e.season_id=NEW.season_id
                       AND e.custody_event_id IS NOT NULL AND e.harvest_reversal_ref IS NULL
                       AND e.currency=cur))
              -- Beside a sale of the same amount, that sale is the one to be told apart. A
              -- reversed sale asks for this only when the named one is reversed too.
              AND (COALESCE(r.harvest_reversed_amount,r.amount)::numeric=NEW.amount::numeric
                   OR NOT EXISTS (SELECT 1 FROM farm_revenue_records e
                     WHERE e.tenant_id=NEW.tenant_id AND e.season_id=NEW.season_id
                       AND e.custody_event_id IS NOT NULL AND e.currency=cur
                       AND (e.harvest_reversal_ref IS NULL)=(r.harvest_reversal_ref IS NULL)
                       AND COALESCE(e.harvest_reversed_amount,e.amount)::numeric=NEW.amount::numeric))
           ) THEN
            RAISE EXCEPTION 'possible_harvest_revenue_requires_review' USING ERRCODE = '55000';
        END IF;
    END IF;
    -- One tenant-wide receipt namespace, including simultaneous claims in other seasons.
    IF TG_OP='INSERT' OR (TG_OP='UPDATE' AND (NEW.harvest_reversal_ref IS DISTINCT FROM OLD.harvest_reversal_ref
       OR NEW.harvest_receipt_line IS DISTINCT FROM OLD.harvest_receipt_line)) THEN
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
    IF TG_OP='INSERT' AND NEW.custody_event_id IS NULL THEN RETURN NEW; END IF;

    -- Typed income may be declared another sale once: its own receipt, the posted sale it is
    -- not, and who says so. Everything typed before stays as it was.
    IF TG_OP='UPDATE' AND OLD.custody_event_id IS NULL AND NEW.custody_event_id IS NULL
       AND OLD.harvest_receipt_line IS NULL AND NULLIF(btrim(NEW.harvest_receipt_line),'') IS NOT NULL
       AND NULLIF(btrim(NEW.harvest_linked_by),'') IS NOT NULL
       AND to_jsonb(OLD) - ARRAY['harvest_receipt_line','distinct_from_receipt_line','harvest_linked_by']
         = to_jsonb(NEW) - ARRAY['harvest_receipt_line','distinct_from_receipt_line','harvest_linked_by']
       AND EXISTS (SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=NEW.tenant_id
              AND r.season_id=NEW.season_id AND r.custody_event_id IS NOT NULL
              AND r.harvest_reversal_ref IS NULL AND r.currency=cur
              AND r.harvest_receipt_line=NEW.distinct_from_receipt_line
              AND (r.amount::numeric=NEW.amount::numeric
                   OR NOT EXISTS (SELECT 1 FROM farm_revenue_records e
                     WHERE e.tenant_id=NEW.tenant_id AND e.season_id=NEW.season_id
                       AND e.custody_event_id IS NOT NULL AND e.harvest_reversal_ref IS NULL
                       AND e.currency=cur AND e.amount::numeric=NEW.amount::numeric))) THEN
        RETURN NEW;
    END IF;

    -- A replacement must identify the reversed receipt for this very sale.
    -- The unique successor index prevents branching and replay across corrections.
    IF TG_OP='INSERT' AND NEW.custody_event_id IS NOT NULL THEN
        IF (NEW.harvest_supersedes_line IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=NEW.tenant_id
                AND r.custody_event_id=NEW.custody_event_id AND r.harvest_reversal_ref IS NOT NULL
                AND r.harvest_receipt_line=NEW.harvest_supersedes_line
                AND r.field_id=NEW.field_id AND r.season_id=NEW.season_id
            )) OR (NEW.harvest_supersedes_line IS NULL AND EXISTS (
                SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=NEW.tenant_id
                AND r.custody_event_id=NEW.custody_event_id
            )) THEN
            RAISE EXCEPTION 'harvest_replacement_conflict' USING ERRCODE = '55000';
        END IF;
    END IF;

    -- An explicitly selected legacy manual row may acquire proof once. Its original
    -- author, date, amount and existing non-null details must all be preserved.
    IF ((TG_OP='INSERT' AND NEW.source='harvest_custody' AND NEW.harvest_linked_by IS NULL
          AND NULLIF(btrim(NEW.created_by),'') IS NOT NULL)
        OR (TG_OP='UPDATE' AND OLD.custody_event_id IS NULL AND OLD.harvest_receipt_line IS NULL
          AND OLD.source='manual' AND NEW.harvest_supersedes_line IS NULL
          AND NULLIF(btrim(NEW.harvest_linked_by),'') IS NOT NULL
          AND (OLD.field_id IS NULL OR OLD.field_id=NEW.field_id)
          AND (OLD.quantity IS NULL OR OLD.quantity=NEW.quantity)
          AND (OLD.unit IS NULL OR OLD.unit=NEW.unit)
          AND (OLD.unit_price IS NULL OR OLD.unit_price=NEW.unit_price)
          AND (OLD.product_name IS NULL OR OLD.product_name=NEW.product_name)
          AND to_jsonb(OLD) - ARRAY['custody_event_id','harvest_receipt_line','harvest_linked_by',
                'field_id','quantity','unit','unit_price','product_name']
            = to_jsonb(NEW) - ARRAY['custody_event_id','harvest_receipt_line','harvest_linked_by',
                'field_id','quantity','unit','unit_price','product_name']
          AND NOT EXISTS (SELECT 1 FROM farm_revenue_records r WHERE r.tenant_id=NEW.tenant_id
                AND r.custody_event_id=NEW.custody_event_id)))
       AND NEW.distinct_from_receipt_line IS NULL AND
       NULLIF(btrim(NEW.harvest_receipt_line),'') IS NOT NULL AND NEW.harvest_reversal_ref IS NULL
       AND NEW.harvest_reversed_amount IS NULL AND NEW.harvest_reversed_at IS NULL
       AND NEW.harvest_reversed_by IS NULL AND NEW.harvest_reversal_reason IS NULL
       AND NEW.amount > 0 AND NEW.amount < 'Infinity'::double precision AND NEW.unit_price > 0
       AND NEW.unit='kg' AND NEW.quantity > 0 AND NEW.currency ~ '^[A-Z]{3}$'
       AND EXISTS (
           SELECT 1 FROM custody_chain_events e
           JOIN harvest_lots l ON l.tenant_id=e.tenant_id AND l.harvest_lot_id=e.harvest_lot_id
           JOIN seasons s ON s.tenant_id=l.tenant_id AND s.season_id=l.season_id AND s.field_id=l.field_id
           WHERE e.tenant_id=NEW.tenant_id AND e.custody_event_id=NEW.custody_event_id
             AND e.event_type='sales' AND e.quantity_kg::double precision=NEW.quantity
             AND (e.quantity_kg * NEW.unit_price::text::numeric)::double precision=NEW.amount
             AND (NEW.revenue_date=(e.occurred_at AT TIME ZONE 'UTC')::date
                  OR (TG_OP='UPDATE' AND NEW.revenue_date=harvest_local_sale_day(
                        NEW.tenant_id, NEW.field_id, e.occurred_at)))
             AND l.crop=NEW.product_name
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
