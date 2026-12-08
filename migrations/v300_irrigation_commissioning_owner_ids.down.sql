-- Refuse rollback if any identity would be lost or normalized.
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL row_security = off;
LOCK TABLE public.irrigation_commissioning_evidence,
    public.irrigation_commissioning_certifications,
    public.irrigation_executability_gates IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.irrigation_commissioning_evidence
        WHERE field_id <> field_id::uuid::text)
       OR EXISTS (SELECT 1 FROM public.irrigation_commissioning_certifications
        WHERE field_id <> field_id::uuid::text OR season_id <> season_id::uuid::text)
       OR EXISTS (SELECT 1 FROM public.irrigation_executability_gates
        WHERE field_id <> field_id::uuid::text OR season_id <> season_id::uuid::text)
    THEN
        RAISE EXCEPTION 'rollback would normalize commissioning identities';
    END IF;
END $$;
-- A non-UUID input raises before any committed DDL; the transaction stays atomic.
ALTER TABLE public.irrigation_commissioning_evidence
    ALTER COLUMN field_id TYPE UUID USING field_id::uuid;
ALTER TABLE public.irrigation_commissioning_certifications
    ALTER COLUMN field_id TYPE UUID USING field_id::uuid,
    ALTER COLUMN season_id TYPE UUID USING season_id::uuid;
ALTER TABLE public.irrigation_executability_gates
    ALTER COLUMN field_id TYPE UUID USING field_id::uuid,
    ALTER COLUMN season_id TYPE UUID USING season_id::uuid;
COMMIT;
