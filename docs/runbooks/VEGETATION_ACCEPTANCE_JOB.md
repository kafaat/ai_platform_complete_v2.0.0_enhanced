# Vegetation acceptance job (manual, one execution)

Source: `tests/railway_recovery/vegetation_acceptance.py` with the pinned helpers
`http_acceptance.py` (sha256 `10857072...fec78`, 27871 bytes) and
`raster_field_fixture.py` (sha256 `48262b5b...c112`, 26018 bytes). The Dockerfile
(`deploy/railway/Dockerfile.vegetation-acceptance`, build context = repo root) verifies both hashes at
build time; the script re-verifies them at start. It never edits the helpers.

## Start command / environment
`python /opt/acceptance/vegetation_acceptance.py` — run once, exits 0 only if every
assertion passed. Never configure auto-restart or a cron schedule.

Required env (Railway references, never literals): `AUTH_BASE_URL`, `PLATFORM_BASE_URL`,
`FRONTEND_BASE_URL`, `VEGETATION_BASE_URL`, `DATABASE_URL` (the `sahool_app` role),
`EXPECTED_FIELD_TRIGGER_SHA256` (must equal the reviewed digest pinned in the script),
`RUN_ID` (fresh, `sahool-vegetation-<8..64 chars>`), `EXPECTED_JWT_ALGORITHM=ES256`.
Railway injects `RAILWAY_PROJECT_ID` / `RAILWAY_ENVIRONMENT_ID`, which must match exactly.
No agent token, HMAC secret or private JWT key is needed: the deployed Vegetation holds
them and its field reads prove the wiring.

## Order of work
1. Config and helper-hash checks (no I/O). 2. Read-only `signal_anomalies` v191 catalog
gate (columns, RLS enable+force, grants, constraints, exactly one tenant policy, zero
triggers). 3. Reviewed field-trigger digest. 4. Core: two owners, MFA, ONE farm.
5. ONE synthetic field A (`fld_syn_<20 hex of sha256(RUN_ID)>`, lat/lon NULL).
6. Vegetation HTTP checks directly and through `/api/vegetation`. 7. Populated-row RLS
probe inside a transaction that is always rolled back. 8. No-field-effects and
no-assets/registry/anomaly rows for the new field.

## Side effects (honest)
Persisted and never deleted: two users/tenants, MFA state, one farm and its `FARM_CREATED`
outbox row (external notification/actuation consumers must stay off), one field and one
append-only geometry-history row. Not written: assets, registry, COG/S3, anomalies (the
probe rolls back), provider/imagery/weather/processing, notifications. `/analyze` and every
anomaly/verification/diagnosis/outcome POST are not called.

A failed run is not retried or cleaned up; use a new `RUN_ID`. Output is one JSON document
with fixed labels, counters and synthetic IDs; bodies, credentials, DB URLs and tracebacks
are never printed. Offline tests: `tests_v9/test_vegetation_acceptance_tooling.py`.
This is not a live acceptance result; the source SHA is verified from Railway deployment
metadata, not from this job.
