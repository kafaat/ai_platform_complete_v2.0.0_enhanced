-- v333. A field can change farms or area. Never attribute old seals using today's owner.
-- Only a newly reviewed harvest can supply the historical baseline for later seasons.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE seasons
    ADD COLUMN IF NOT EXISTS harvest_farm_id text,
    ADD COLUMN IF NOT EXISTS harvest_field_area_ha numeric,
    ADD COLUMN IF NOT EXISTS harvest_snapshot_at timestamptz;

CREATE OR REPLACE FUNCTION harvest_farm_snapshot_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    IF TG_OP='INSERT' THEN
        IF NEW.harvest_farm_id IS NOT NULL OR NEW.harvest_field_area_ha IS NOT NULL
           OR NEW.harvest_snapshot_at IS NOT NULL THEN
            RAISE EXCEPTION 'harvest_snapshot_server_owned' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;
    IF ROW(NEW.harvest_farm_id,NEW.harvest_field_area_ha,NEW.harvest_snapshot_at)
       IS DISTINCT FROM ROW(OLD.harvest_farm_id,OLD.harvest_field_area_ha,OLD.harvest_snapshot_at) THEN
        RAISE EXCEPTION 'harvest_snapshot_immutable' USING ERRCODE = '55000';
    END IF;
    IF OLD.harvest_digest IS NULL AND NEW.harvest_digest IS NOT NULL THEN
        SELECT f.farm_id,f.area_ha INTO NEW.harvest_farm_id,NEW.harvest_field_area_ha
        FROM fields f WHERE f.tenant_id=NEW.tenant_id AND f.field_id=NEW.field_id FOR SHARE;
        IF NOT FOUND OR NULLIF(btrim(NEW.harvest_farm_id),'') IS NULL THEN
            RAISE EXCEPTION 'harvest_farm_unavailable' USING ERRCODE = '55000';
        END IF;
        -- The v331 reconciled_at is transaction time. Also bound actual sealing time.
        NEW.harvest_snapshot_at := clock_timestamp();
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS harvest_farm_snapshot ON seasons;
CREATE TRIGGER harvest_farm_snapshot BEFORE INSERT OR UPDATE ON seasons
FOR EACH ROW EXECUTE FUNCTION harvest_farm_snapshot_guard();
COMMIT;
