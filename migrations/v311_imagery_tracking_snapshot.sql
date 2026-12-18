-- Guard the tracking snapshot independently of the installed v307 routines.
BEGIN;
SET LOCAL lock_timeout = '15s';

ALTER TABLE public.imagery_automation_fields
    ADD COLUMN IF NOT EXISTS tracking_revision bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS geometry_version bigint;

CREATE OR REPLACE FUNCTION public.bump_imagery_tracking_revision()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF
        ROW(NEW.tenant_id, NEW.geometry_version, NEW.bbox_west, NEW.bbox_south,
            NEW.bbox_east, NEW.bbox_north, NEW.last_image_id, NEW.last_image_date,
            NEW.last_indicator_job, NEW.new_images_found, NEW.check_errors)
        IS DISTINCT FROM
        ROW(OLD.tenant_id, OLD.geometry_version, OLD.bbox_west, OLD.bbox_south,
            OLD.bbox_east, OLD.bbox_north, OLD.last_image_id, OLD.last_image_date,
            OLD.last_indicator_job, OLD.new_images_found, OLD.check_errors)
    THEN
        IF OLD.geometry_version IS NOT NULL AND current_user <> 'sahool_imagery_snapshot_owner' THEN
            RAISE EXCEPTION 'versioned imagery tracking requires a guarded snapshot'
                USING ERRCODE = 'object_not_in_prerequisite_state';
        END IF;
        NEW.tracking_revision := OLD.tracking_revision + 1;
    ELSE
        NEW.tracking_revision := OLD.tracking_revision;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_bump_imagery_tracking_revision ON public.imagery_automation_fields;
CREATE TRIGGER trg_bump_imagery_tracking_revision BEFORE UPDATE ON public.imagery_automation_fields
FOR EACH ROW EXECUTE FUNCTION public.bump_imagery_tracking_revision();

DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sahool_imagery_snapshot_owner') THEN
        CREATE ROLE sahool_imagery_snapshot_owner NOLOGIN;
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO sahool_imagery_snapshot_owner;
-- A row lock needs UPDATE on one column. The definer never updates fields.
GRANT SELECT (field_id, tenant_id, geometry_version), UPDATE (geometry_version)
    ON public.fields TO sahool_imagery_snapshot_owner;
GRANT SELECT, INSERT, UPDATE ON public.imagery_automation_fields TO sahool_imagery_snapshot_owner;

CREATE OR REPLACE FUNCTION public.write_imagery_tracking_snapshot(
    p_field varchar, p_tenant uuid, p_geometry_version bigint, p_tracking_revision bigint,
    p_bounds double precision[], p_scene varchar, p_captured date, p_job varchar,
    p_images integer, p_errors integer
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    current_version bigint;
    saved_revision bigint;
BEGIN
    IF p_tenant IS NULL
       OR p_tenant::text IS DISTINCT FROM NULLIF(current_setting('app.current_tenant', true), '')
       OR array_length(p_bounds, 1) IS DISTINCT FROM 4 THEN
        RETURN NULL;
    END IF;

    -- Serialize with the field owner's geometry edit while validating and writing.
    SELECT f.geometry_version INTO current_version
    FROM public.fields f
    WHERE f.field_id = p_field AND f.tenant_id = p_tenant
    FOR SHARE;
    IF NOT FOUND OR current_version IS DISTINCT FROM p_geometry_version THEN
        RETURN NULL;
    END IF;

    IF p_tracking_revision IS NULL THEN
        INSERT INTO public.imagery_automation_fields (
            field_id, tenant_id, geometry_version, bbox_west, bbox_south, bbox_east, bbox_north,
            last_image_id, last_image_date, last_indicator_job, new_images_found, check_errors
        ) VALUES (
            p_field, p_tenant, p_geometry_version, p_bounds[1], p_bounds[2], p_bounds[3], p_bounds[4],
            p_scene, p_captured, p_job, p_images, p_errors
        ) ON CONFLICT (field_id) DO NOTHING
        RETURNING tracking_revision INTO saved_revision;
    ELSE
        UPDATE public.imagery_automation_fields
        SET geometry_version = p_geometry_version,
            bbox_west = p_bounds[1], bbox_south = p_bounds[2],
            bbox_east = p_bounds[3], bbox_north = p_bounds[4],
            last_image_id = p_scene, last_image_date = p_captured, last_indicator_job = p_job,
            -- Measurements from an identified earlier geometry do not describe the new geometry.
            last_ndvi_mean = CASE WHEN geometry_version <> p_geometry_version THEN NULL ELSE last_ndvi_mean END,
            last_ndvi_date = CASE WHEN geometry_version <> p_geometry_version THEN NULL ELSE last_ndvi_date END,
            last_ndmi_mean = CASE WHEN geometry_version <> p_geometry_version THEN NULL ELSE last_ndmi_mean END,
            last_ndmi_date = CASE WHEN geometry_version <> p_geometry_version THEN NULL ELSE last_ndmi_date END,
            last_msi_mean = CASE WHEN geometry_version <> p_geometry_version THEN NULL ELSE last_msi_mean END,
            last_msi_date = CASE WHEN geometry_version <> p_geometry_version THEN NULL ELSE last_msi_date END,
            last_checked_at = now(), new_images_found = p_images, check_errors = p_errors
        WHERE field_id = p_field AND tenant_id = p_tenant AND tracking_revision = p_tracking_revision
          AND (geometry_version IS DISTINCT FROM p_geometry_version OR last_image_date IS NULL
               OR p_captured >= last_image_date)
        RETURNING tracking_revision INTO saved_revision;
    END IF;
    RETURN saved_revision;
END $$;
ALTER FUNCTION public.write_imagery_tracking_snapshot(varchar, uuid, bigint, bigint, double precision[], varchar, date, varchar, integer, integer)
    OWNER TO sahool_imagery_snapshot_owner;
REVOKE ALL ON FUNCTION public.write_imagery_tracking_snapshot(varchar, uuid, bigint, bigint, double precision[], varchar, date, varchar, integer, integer)
    FROM PUBLIC;

DO $$
DECLARE account text;
BEGIN
    FOR account IN SELECT rolname FROM pg_roles
        WHERE rolname IN ('sahool_platform', 'sahool_platform_jobs')
    LOOP
        EXECUTE format('GRANT EXECUTE ON FUNCTION public.write_imagery_tracking_snapshot(varchar, uuid, bigint, bigint, double precision[], varchar, date, varchar, integer, integer) TO %I', account);
    END LOOP;
END $$;

COMMIT;
