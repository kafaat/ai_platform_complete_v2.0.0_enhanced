-- Preserve canonical field/season IDs (fields.py: fld_..., ssn_...).
-- v177 used UUID for these five columns; v168 projects and v175 graphs use TEXT.
-- Existing UUIDs retain their exact canonical text; no identity mapping is inferred.
-- No permission, status, evidence, certification or activation change.
BEGIN;
SET LOCAL lock_timeout = '15s';
ALTER TABLE public.irrigation_commissioning_evidence
    ALTER COLUMN field_id TYPE TEXT USING field_id::text;
ALTER TABLE public.irrigation_commissioning_certifications
    ALTER COLUMN field_id TYPE TEXT USING field_id::text,
    ALTER COLUMN season_id TYPE TEXT USING season_id::text;
ALTER TABLE public.irrigation_executability_gates
    ALTER COLUMN field_id TYPE TEXT USING field_id::text,
    ALTER COLUMN season_id TYPE TEXT USING season_id::text;
COMMIT;
