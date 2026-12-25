-- v334 (ADR-0060): what was measured of an irrigation is written once.
--
-- A metered run is one of the two proofs of a valve's flow, and the volume of every automatic
-- opening is computed from that flow. The application's role could change the time, field or
-- actuator of a stored run with one UPDATE, so another valve's water, or an old run made to look
-- new, would have counted as proof. No code updates or deletes these four tables: a correction is
-- a new receipt, observation or truth.
--
-- UPDATE, DELETE and TRUNCATE are refused for every role by trigger, the table owner included.
-- INSERT is unchanged. Additive: no row is read or rewritten, no table, column or policy changes.
-- Safe to run again. It does not stop who may alter the schema, or a forged INSERT.
BEGIN;
SET LOCAL lock_timeout = '15s';

CREATE OR REPLACE FUNCTION as_applied_evidence_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    RAISE EXCEPTION '% is append-only (% refused)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = '55000';
END
$$;

DO $$
DECLARE
    evidence text;
BEGIN
    FOREACH evidence IN ARRAY ARRAY[
        'as_applied_irrigation_runs',
        'as_applied_irrigation_receipts',
        'as_applied_irrigation_observations',
        'canonical_as_applied_irrigation_truths'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS as_applied_evidence_no_change ON %I', evidence);
        EXECUTE format(
            'CREATE TRIGGER as_applied_evidence_no_change BEFORE UPDATE OR DELETE ON %I'
            ' FOR EACH ROW EXECUTE FUNCTION as_applied_evidence_append_only()', evidence);
        EXECUTE format('DROP TRIGGER IF EXISTS as_applied_evidence_no_truncate ON %I', evidence);
        EXECUTE format(
            'CREATE TRIGGER as_applied_evidence_no_truncate BEFORE TRUNCATE ON %I'
            ' FOR EACH STATEMENT EXECUTE FUNCTION as_applied_evidence_append_only()', evidence);
    END LOOP;
END $$;
COMMIT;
