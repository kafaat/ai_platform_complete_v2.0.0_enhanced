-- Refuse rollback if any season would be lost or its spelling would change.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL row_security=off;
SET LOCAL search_path=pg_catalog,public,pg_temp;
DO $migration$
DECLARE
    current_type regtype;
    emitter text;
BEGIN
    LOCK TABLE public.field_lifecycle IN ACCESS EXCLUSIVE MODE;
    SELECT atttypid::regtype INTO current_type
      FROM pg_attribute WHERE attrelid='public.field_lifecycle'::regclass
       AND attname='season_id' AND NOT attisdropped;
    IF current_type='text'::regtype THEN
        IF EXISTS (SELECT FROM public.field_lifecycle
            WHERE season_id::text !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') THEN
            RAISE EXCEPTION 'cannot roll back a text lifecycle season identity';
        END IF;
        ALTER TABLE public.field_lifecycle ALTER COLUMN season_id TYPE uuid USING season_id::uuid;
    ELSIF current_type IS DISTINCT FROM 'uuid'::regtype THEN
        RAISE EXCEPTION 'unexpected lifecycle season type: %',current_type;
    END IF;
    SELECT pg_get_functiondef('public.trg_lifecycle_transition_emit_event()'::regprocedure)
      INTO emitter;
    IF position('v_season_id  public.field_lifecycle.season_id%TYPE;' in emitter)>0 THEN
        EXECUTE replace(emitter,'v_season_id  public.field_lifecycle.season_id%TYPE;','v_season_id  UUID;');
    ELSIF position('v_season_id  UUID;' in emitter)=0 THEN
        RAISE EXCEPTION 'unexpected lifecycle season declaration';
    END IF;
END
$migration$;
COMMIT;
