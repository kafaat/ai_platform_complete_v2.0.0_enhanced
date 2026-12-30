-- The platform stores both UUID lookalikes and ssn_... as text in seasons.
-- v18 aligned field_id. Make the lifecycle and the v318 event use the same
-- season identity, preserving historical UUIDs and the existing unique indexes.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL search_path=pg_catalog,public,pg_temp;
DO $migration$
DECLARE
    current_type regtype;
    emitter text;
BEGIN
    SELECT atttypid::regtype INTO current_type
      FROM pg_attribute WHERE attrelid='public.field_lifecycle'::regclass
       AND attname='season_id' AND NOT attisdropped;
    IF current_type='uuid'::regtype THEN
        ALTER TABLE public.field_lifecycle ALTER COLUMN season_id TYPE text USING season_id::text;
    ELSIF current_type IS DISTINCT FROM 'text'::regtype THEN
        RAISE EXCEPTION 'unexpected lifecycle season type: %',current_type;
    END IF;
    -- Preserve the complete v318 event definition and its grants. Replace only
    -- the local variable declaration. Never replace an unknown event emitter.
    SELECT pg_get_functiondef('public.trg_lifecycle_transition_emit_event()'::regprocedure)
      INTO emitter;
    IF position('emit_event_with_threads(' in emitter)=0 THEN
        RAISE EXCEPTION 'v347 requires the v318 lifecycle event emitter';
    END IF;
    IF position('v_season_id  UUID;' in emitter)>0 THEN
        EXECUTE replace(emitter,'v_season_id  UUID;','v_season_id  public.field_lifecycle.season_id%TYPE;');
    ELSIF position('v_season_id  public.field_lifecycle.season_id%TYPE;' in emitter)=0 THEN
        RAISE EXCEPTION 'unexpected lifecycle season declaration';
    END IF;
END
$migration$;
COMMIT;
